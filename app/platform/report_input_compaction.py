"""Lossless, model-readable packing for large flow-template writer inputs."""

import hashlib
import json
from collections import Counter

FACT_KEYS = {"value", "unit", "status", "verification", "evidence_ids"}


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def pack_facts(facts):
    evidence, evidence_index, attributes, attribute_index = [], {}, [], {}
    columns, column_index = [], {}
    string_counts = Counter()

    def count_values(value):
        if isinstance(value, dict):
            if set(value) == FACT_KEYS and isinstance(value["value"], str):
                string_counts[value["value"]] += 1
            else:
                for item in value.values():
                    count_values(item)
        elif isinstance(value, list):
            for item in value:
                count_values(item)

    count_values(facts)
    shared_values = [
        value
        for value, count in string_counts.items()
        if (len(value.encode()) - 16) * count > len(value.encode()) + 8
    ]
    shared_lookup = {value: index for index, value in enumerate(shared_values)}

    def intern(value, items, indices):
        key = _json(value)
        if key not in indices:
            indices[key] = len(items)
            items.append(value)
        return indices[key]

    def encode_fact(value, row_id=None):
        meta = [value["unit"], value["status"], value["verification"]]
        proof = [
            intern(item, evidence, evidence_index) for item in value["evidence_ids"]
        ]
        compact_proof = proof[0] if len(proof) == 1 else proof
        content = (
            {"$rowid": True}
            if row_id is not None and value["value"] == row_id
            else encode(value["value"])
        )
        return [content, intern(meta, attributes, attribute_index), compact_proof]

    def encode(value):
        if isinstance(value, list):
            return [encode(item) for item in value]
        if isinstance(value, str) and value in shared_lookup:
            return {"$value": shared_lookup[value]}
        if not isinstance(value, dict):
            return value
        if set(value) == FACT_KEYS and isinstance(value["evidence_ids"], list):
            return {"$fact": encode_fact(value)}
        if (
            set(value) == {"order", "rows"}
            and isinstance(value["order"], list)
            and isinstance(value["rows"], dict)
            and all(isinstance(row, dict) for row in value["rows"].values())
        ):
            records = []
            all_facts = all(
                set(cell) == FACT_KEYS and isinstance(cell["evidence_ids"], list)
                for row in value["rows"].values()
                for cell in row.values()
                if isinstance(cell, dict)
            ) and all(
                isinstance(cell, dict)
                for row in value["rows"].values()
                for cell in row.values()
            )
            for key, row in value["rows"].items():
                if all_facts:
                    cells = [encode_fact(item, key) for item in row.values()]
                    column = intern(
                        {"names": list(row), "attributes": [cell[1] for cell in cells]},
                        columns,
                        column_index,
                    )
                    records.append(
                        [
                            key,
                            column,
                            [cell[0] for cell in cells],
                            [cell[2] for cell in cells],
                        ]
                    )
                else:
                    column = intern({"names": list(row)}, columns, column_index)
                    records.append(
                        [key, column, [encode(item) for item in row.values()]]
                    )
            indices = {key: index for index, key in enumerate(value["rows"])}
            indexed = all(key in indices for key in value["order"])
            order = (
                [indices[key] for key in value["order"]] if indexed else value["order"]
            )
            return {"$rowset": [order, records, all_facts, indexed]}
        if len(value) == 1 and next(iter(value)) in {
            "$fact",
            "$rowset",
            "$object",
            "$rowid",
            "$value",
        }:
            return {"$object": [[key, encode(item)] for key, item in value.items()]}
        return {key: encode(item) for key, item in value.items()}

    encoded = encode(facts)
    return {
        "format": "fact-tables-v1",
        "attributes": attributes,
        "evidence_aliases": "e1-based",
        "shared_values": shared_values,
        "columns": columns,
        "data": encoded,
    }, evidence


def unpack_facts(packed, evidence):
    def decode_fact(value, row_id=None):
        item, attr, proofs = value
        unit, status, verification = packed["attributes"][attr]
        proofs = [proofs] if isinstance(proofs, int) else proofs
        decoded = (
            row_id if item == {"$rowid": True} and row_id is not None else decode(item)
        )
        return {
            "value": decoded,
            "unit": unit,
            "status": status,
            "verification": verification,
            "evidence_ids": [evidence[index] for index in proofs],
        }

    def decode(value):
        if isinstance(value, list):
            return [decode(item) for item in value]
        if not isinstance(value, dict):
            return value
        if set(value) == {"$fact"}:
            return decode_fact(value["$fact"])
        if set(value) == {"$rowset"}:
            order, records, all_facts, indexed = value["$rowset"]
            if indexed:
                order = [records[index][0] for index in order]
            rows = {}
            for record in records:
                key, index, cells = record[:3]
                column = packed["columns"][index]
                if all_facts:
                    cells = [
                        decode_fact([cell, attr, proof], key)
                        for cell, attr, proof in zip(
                            cells, column["attributes"], record[3], strict=True
                        )
                    ]
                else:
                    cells = [decode(cell) for cell in cells]
                rows[key] = dict(zip(column["names"], cells, strict=True))
            return {
                "order": order,
                "rows": rows,
            }
        if set(value) == {"$object"}:
            return {key: decode(item) for key, item in value["$object"]}
        if set(value) == {"$value"}:
            return packed["shared_values"][value["$value"]]
        return {key: decode(item) for key, item in value.items()}

    return decode(packed["data"])


def pack_schema(schema):
    counts, values = Counter(), {}

    def collect(node):
        if isinstance(node, dict):
            key = _json(node)
            if len(key) >= 120:
                counts[key] += 1
                values[key] = node
            for value in node.values():
                collect(value)
        elif isinstance(node, list):
            for value in node:
                collect(value)

    collect(schema)
    candidates = [
        key
        for key, count in counts.items()
        if count > 1 and (count - 1) * len(key) > 50 * count
    ]
    candidates.sort(key=len)
    lookup = {key: index for index, key in enumerate(candidates)}

    def encode(node, *, own=None):
        if isinstance(node, dict):
            key = _json(node)
            if key in lookup and key != own:
                return {"$schema_ref": lookup[key]}
            if set(node) in ({"$schema_ref"}, {"$schema_object"}, {"$schema_repeat"}):
                return {
                    "$schema_object": [
                        [key, encode(value)] for key, value in node.items()
                    ]
                }
            encoded = {key: encode(value) for key, value in node.items()}
            if (
                len(encoded) >= 3
                and all(
                    isinstance(value, dict) and set(value) == {"$schema_ref"}
                    for value in encoded.values()
                )
                and len({value["$schema_ref"] for value in encoded.values()}) == 1
            ):
                return {"$schema_repeat": [list(encoded), next(iter(encoded.values()))]}
            return encoded
        if isinstance(node, list):
            return [encode(value) for value in node]
        return node

    return {
        "format": "schema-dictionary-v1",
        "shared": [encode(values[key], own=key) for key in candidates],
        "root": encode(schema),
    }


def unpack_schema(packed):
    def decode(node):
        if isinstance(node, dict):
            if set(node) == {"$schema_ref"}:
                return decode(packed["shared"][node["$schema_ref"]])
            if set(node) == {"$schema_object"}:
                return {key: decode(value) for key, value in node["$schema_object"]}
            if set(node) == {"$schema_repeat"}:
                keys, value = node["$schema_repeat"]
                return {key: decode(value) for key in keys}
            return {key: decode(value) for key, value in node.items()}
        if isinstance(node, list):
            return [decode(value) for value in node]
        return node

    return decode(packed["root"])


def pack_sources(sources, evidence, facts):
    """Reference identical question text and evidence metadata, never omit sources."""
    questions = facts.get("source_questions", {}).get("rows", {})
    source_keys = {"kind", "version_id", "locator", "extraction_version", "text"}
    if (
        sources
        and len(evidence) == len(sources)
        and list(evidence) == [f"s{index}" for index in range(1, len(sources) + 1)]
    ):
        first = sources[0]
        same_metadata = all(
            set(source) == source_keys
            and all(
                source[name] == first[name]
                for name in ("kind", "version_id", "extraction_version")
            )
            and isinstance(source["locator"], str)
            and source["locator"].startswith("question:")
            and source["text"]
            == questions.get(source["locator"].removeprefix("question:"), {})
            .get("question", {})
            .get("value")
            for source in sources
        )
        if same_metadata:
            expected = {
                f"s{index}": {
                    **{
                        name: source[name]
                        for name in (
                            "kind",
                            "version_id",
                            "locator",
                            "extraction_version",
                        )
                    },
                    "value_sha256": hashlib.sha256(
                        _json(source["text"]).encode()
                    ).hexdigest(),
                }
                for index, source in enumerate(sources, 1)
            }
            if expected == evidence:
                return {
                    "format": "question-source-v1",
                    "kind": first["kind"],
                    "version_id": first["version_id"],
                    "extraction_version": first["extraction_version"],
                    "question_ids": [
                        source["locator"].removeprefix("question:")
                        for source in sources
                    ],
                    "citations": "s1-based",
                }
    repeated = Counter(
        item for source in sources for item in source.values() if isinstance(item, str)
    )
    shared, lookup, column_sets, column_lookup = [], {}, [], {}

    def intern(value, values, indices):
        key = _json(value)
        if key not in indices:
            indices[key] = len(values)
            values.append(value)
        return indices[key]

    records = []
    for source in sources:
        row_id = str(source.get("locator", "")).removeprefix("question:")
        question = questions.get(row_id, {}).get("question", {}).get("value")
        columns = intern(list(source), column_sets, column_lookup)
        values = []
        for name, value in source.items():
            if name == "text" and isinstance(value, str) and value == question:
                values.append({"$question": row_id})
            elif (
                isinstance(value, str)
                and repeated[value] > 1
                and len(value.encode()) > 8
            ):
                values.append({"$shared": intern(value, shared, lookup)})
            elif (
                isinstance(value, dict)
                and len(value) == 1
                and next(iter(value)) in {"$question", "$shared", "$literal"}
            ):
                values.append({"$literal": value})
            else:
                values.append(value)
        records.append([columns, values])
    source_index = {}
    for index, source in enumerate(sources):
        if not isinstance(source.get("text"), str) or not all(
            key in source
            for key in ("kind", "version_id", "locator", "extraction_version")
        ):
            continue
        ref = {
            key: source[key]
            for key in ("kind", "version_id", "locator", "extraction_version")
        }
        ref["value_sha256"] = hashlib.sha256(_json(source["text"]).encode()).hexdigest()
        source_index.setdefault(_json(ref), index)
    citations = {}
    for key, entry in evidence.items():
        matched = source_index.get(_json(entry))
        citations[key] = (
            {"$source": matched} if matched is not None else {"$literal": entry}
        )
    return {
        "format": "source-table-v1",
        "shared": shared,
        "columns": column_sets,
        "records": records,
        "citations": citations,
    }


def unpack_sources(bundle, facts):
    questions = facts.get("source_questions", {}).get("rows", {})
    if bundle["format"] == "question-source-v1":
        sources = [
            {
                "kind": bundle["kind"],
                "version_id": bundle["version_id"],
                "locator": "question:" + identity,
                "extraction_version": bundle["extraction_version"],
                "text": questions[identity]["question"]["value"],
            }
            for identity in bundle["question_ids"]
        ]
        evidence = {
            f"s{index}": {
                **{
                    name: source[name]
                    for name in ("kind", "version_id", "locator", "extraction_version")
                },
                "value_sha256": hashlib.sha256(
                    _json(source["text"]).encode()
                ).hexdigest(),
            }
            for index, source in enumerate(sources, 1)
        }
        return sources, evidence
    sources = []
    for column_index, values in bundle["records"]:
        row = {}
        for key, value in zip(bundle["columns"][column_index], values, strict=True):
            if isinstance(value, dict) and set(value) == {"$question"}:
                value = questions[value["$question"]]["question"]["value"]
            elif isinstance(value, dict) and set(value) == {"$shared"}:
                value = bundle["shared"][value["$shared"]]
            elif isinstance(value, dict) and set(value) == {"$literal"}:
                value = value["$literal"]
            row[key] = value
        sources.append(row)
    evidence = {}
    for key, value in bundle["citations"].items():
        if "$source" in value:
            source = sources[value["$source"]]
            evidence[key] = {
                name: source[name]
                for name in ("kind", "version_id", "locator", "extraction_version")
            }
            evidence[key]["value_sha256"] = hashlib.sha256(
                _json(source["text"]).encode()
            ).hexdigest()
        else:
            evidence[key] = value["$literal"]
    return sources, evidence


def compact_flow_payload(sources, template, *, force=False):
    """Return one exact input representation for both budget and provider calls."""
    original = {"sources": sources, "template": template}
    if not force and len(json.dumps(original, ensure_ascii=False).encode()) < 35000:
        return original, False
    facts, _server_evidence_ids = pack_facts(template["facts"])
    schema = pack_schema(template["authored_schema"])
    bundle = pack_sources(sources, template["evidence"], template["facts"])
    candidate = {
        "sources": bundle,
        "template": {
            **template,
            "facts": facts,
            "authored_schema": schema,
            "evidence": {"source_table": "citations"},
        },
    }
    if len(json.dumps(candidate, ensure_ascii=False).encode()) >= len(
        json.dumps(original, ensure_ascii=False).encode()
    ):
        return original, False
    return candidate, True
