#!/usr/bin/env python3
"""Validate every fixture file against schema/fixture.schema.json, plus the rules the schema cannot express."""
import ipaddress
import json
import sys
from pathlib import Path

import yaml
from cryptography import x509
from cryptography.x509.oid import NameOID
from jsonschema import Draft202012Validator

ROOT = Path(__file__).resolve().parent.parent
FIXTURE_DIRS = ["discovery", "tls", "metrics"]


def canonical_san(name):
    kind, _, value = name.partition(":")
    return f"IP:{ipaddress.ip_address(value)}" if kind == "IP" else name


def host_port_error(value):
    host, _, port = value.rpartition(":")
    if not 0 <= int(port) <= 65535:
        return f"port {port} out of range"
    if host.startswith("["):
        try:
            ipaddress.IPv6Address(host[1:-1])
        except ValueError:
            return f"{host} is not a bracketed IPv6 address"
    return None


def cert_names(path):
    cert = x509.load_pem_x509_certificate(path.read_bytes())
    cn = [a.value for a in cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)]
    try:
        ext = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    except x509.ExtensionNotFound:
        return cn, []
    san = []
    for name in ext:
        if isinstance(name, x509.DNSName):
            san.append(f"DNS:{name.value}")
        elif isinstance(name, x509.IPAddress):
            san.append(f"IP:{name.value}")
        else:
            san.append(f"{type(name).__name__}:{name.value}")
    return cn, san


def host_key(host):
    return (host["host"], host["port"], host.get("tlsName"))


def check_provider_row(row):
    errors = []
    refreshes = row["input"]["refreshes"]
    expected = row["expect"]["refreshes"]
    if len(expected) != len(refreshes):
        errors.append("expect.refreshes count differs from input.refreshes count")
        return errors
    if "error" in expected[0]:
        errors.append("refresh 0 runs at client initialization and must return hosts")
    options = row["config"]["discovery"].get("dns") or row["config"]["discovery"].get("aws")
    if any(r.get("unanswered") for r in refreshes) and "timeout_ms" not in options:
        errors.append("a row with an unanswered refresh must set timeout_ms")
    previous = []
    for i, step in enumerate(expected):
        seeds = sorted(map(host_key, step["seeds"]))
        if "error" in step or (i > 0 and not step["hosts"]):
            if seeds != previous:
                errors.append(f"refresh {i}: seeds must be the previous seeds when the refresh returns no host")
        elif seeds != sorted(map(host_key, step["hosts"])):
            errors.append(f"refresh {i}: seeds must equal hosts")
        previous = seeds
    for i, refresh in enumerate(refreshes):
        for record in refresh.get("records", []):
            if record["type"] in ("A", "AAAA"):
                try:
                    address = ipaddress.ip_address(record["address"])
                except ValueError:
                    errors.append(f"refresh {i}: {record['name']}: {record['address']} is not an IP address")
                    continue
                if (address.version == 4) != (record["type"] == "A"):
                    errors.append(f"refresh {i}: {record['name']}: {record['address']} is not a {record['type']} address")
        ids = [instance["id"] for instance in refresh.get("instances", [])]
        if len(ids) != len(set(ids)):
            errors.append(f"refresh {i}: duplicate instance id")
    return errors


def merged(base, override):
    result = dict(base)
    for key, value in override.items():
        result[key] = merged(base.get(key, {}), value) if isinstance(value, dict) else value
    return result


def check_metrics_row(row):
    errors = []
    observations = {}
    put_prefixes = set()
    for i, step in enumerate(row["input"]["steps"]):
        (verb, arg), = step.items()
        if verb == "enable":
            sampler = merged(row["config"]["metrics"], arg).get("extended", {}).get("operational", {}).get("sampler", {})
            if sampler.get("threshold", 1) > sampler.get("range", 1):
                errors.append(f"step {i}: sampler threshold is above its range")
        elif verb == "run":
            if arg["op"] == "put":
                put_prefixes.add(arg["prefix"])
            elif arg["op"] == "get" and arg["prefix"] not in put_prefixes:
                errors.append(f"step {i}: gets prefix {arg['prefix']}, which no earlier step puts")
            elif arg["op"] == "get-missing" and arg["prefix"] in put_prefixes:
                errors.append(f"step {i}: get-missing on prefix {arg['prefix']}, which an earlier step puts")
        elif verb in ("snapshot", "files"):
            if arg in observations:
                errors.append(f"step {i}: observation {arg} is named twice")
            observations[arg] = (verb, i)
    for i, check in enumerate(row.get("expect", {}).get("checks", [])):
        names = [check["at"]] if "at" in check else check["delta"]
        for name in names:
            if name not in observations:
                errors.append(f"check {i}: {name} is not an observation of this row")
        if any(name not in observations for name in names):
            continue
        kinds = {observations[name][0] for name in names}
        if "delta" in check:
            if kinds != {"snapshot"}:
                errors.append(f"check {i}: delta compares snapshots only")
            elif observations[names[0]][1] >= observations[names[1]][1]:
                errors.append(f"check {i}: delta must name the earlier snapshot first")
        if kinds == {"files"} and check["field"] not in ("count", "bytes"):
            errors.append(f"check {i}: a files observation has count and bytes only")
        if "between" in check and check["between"][0] > check["between"][1]:
            errors.append(f"check {i}: between is not in order")
    return errors


def check_collision_row(row):
    errors = []
    names = [peer["nodeName"] for peer in row["input"]]
    if len(names) != len(set(names)):
        errors.append("duplicate nodeName in input")
    for peer in row["input"]:
        hosts = peer["hosts"] if "hosts" in peer else [peer]
        addresses = [(h["host"].lower(), h["port"]) for h in hosts]
        if len(addresses) != len(set(addresses)):
            errors.append(f"input peer {peer['nodeName']} repeats a host and port")
    if "expect" not in row:
        return errors
    nodes = row["expect"]["nodes"]
    provider = row["config"]["translation"]["provider"]
    collided = set()
    pairs = set()
    for name in nodes:
        if name not in names:
            errors.append(f"expect.nodes: {name} is not an input peer")
    for error in row["expect"]["errors"]:
        facts = error["messageContains"]
        pair = frozenset(facts["nodeNames"])
        if pair in pairs:
            errors.append(f"collision {sorted(pair)} listed twice")
        pairs.add(pair)
        for name in facts["nodeNames"]:
            if name not in names:
                errors.append(f"collision names {name}, which is not an input peer")
            if name in nodes:
                errors.append(f"collision names {name}, which is also in expect.nodes")
        collided |= pair
        if facts["translator"] != provider:
            errors.append(f"collision names translator {facts['translator']}, config uses {provider}")
    for name in names:
        if name not in nodes and name not in collided:
            errors.append(f"input peer {name} is neither in expect.nodes nor in a collision")
    return errors


def check_file(path, validator):
    errors = []
    doc = yaml.safe_load(path.read_text())

    for e in sorted(validator.iter_errors(doc), key=lambda e: list(e.absolute_path)):
        errors.append(f"/{'/'.join(str(p) for p in e.absolute_path)}: {e.message}")
    if errors or not isinstance(doc, dict):
        return errors

    seen = set()
    for row in doc["rows"]:
        if row["case"] in seen:
            errors.append(f"{row['case']}: duplicate case")
        seen.add(row["case"])

    if doc["kind"] in ("translate", "collision"):
        for row in doc["rows"]:
            port_map = row["config"].get("translation", {}).get("port_map", {})
            for key, value in port_map.items():
                for kind, text in (("key", key), ("value", value)):
                    if (kind == "value" or ":" in text) and (error := host_port_error(text)):
                        errors.append(f"{row['case']}: port_map {kind} {text}: {error}")

    if doc["kind"] == "collision":
        for row in doc["rows"]:
            errors += [f"{row['case']}: {error}" for error in check_collision_row(row)]

    if doc["kind"] == "merge":
        for row in doc["rows"]:
            if "expect" in row and len(row["expect"]["snapshots"]) != len(row["input"]["discoveryResults"]):
                errors.append(f"{row['case']}: snapshot count differs from discoveryResults count")

    if doc["kind"] in ("dns", "aws-tags"):
        for row in doc["rows"]:
            if "expect" in row:
                errors += [f"{row['case']}: {error}" for error in check_provider_row(row)]

    if doc["kind"] == "metrics-collection":
        for row in doc["rows"]:
            errors += [f"{row['case']}: {error}" for error in check_metrics_row(row)]

    if doc["kind"] == "tls":
        shapes = doc["shapes"]
        certs = path.parent / "certs"
        for row in doc["rows"]:
            if row["input"]["shape"] not in shapes:
                errors.append(f"{row['case']}: unknown shape {row['input']['shape']}")
        for name, shape in shapes.items():
            pem = certs / f"{name}.pem"
            if not pem.is_file():
                errors.append(f"shape {name}: {pem.relative_to(ROOT)} not found")
                continue
            cn, san = cert_names(pem)
            if cn != [shape["subjectCN"]]:
                errors.append(f"shape {name}: certificate CN {cn} does not match subjectCN {shape['subjectCN']}")
            if san != [canonical_san(s) for s in shape["san"]]:
                errors.append(f"shape {name}: certificate SAN {san} does not match san {shape['san']}")
        for pem in sorted(certs.glob("*.pem")):
            if pem.stem not in shapes:
                errors.append(f"{pem.relative_to(ROOT)}: no shape {pem.stem}")
    return errors


def main():
    validator = Draft202012Validator(json.loads((ROOT / "schema/fixture.schema.json").read_text()))
    files = sorted(p for d in FIXTURE_DIRS for p in (ROOT / d).rglob("*.yaml"))
    failed = False

    for path in files:
        for error in check_file(path, validator):
            print(f"{path.relative_to(ROOT)}: {error}")
            failed = True

    print(f"{len(files)} fixture files checked")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
