"""Render the scenario agent's independent judgments in the advertised native format."""
from copy import deepcopy


def native_answers(response, guide, schema, *, criteria=(), sources=None):
    def selection(text, quote):
        if not quote or quote not in text:
            return None
        before = text[:text.index(quote)]
        first = before.count("\n") + 1
        span = {"first": first, "last": first + quote.count("\n")}
        if quote != "\n".join(text.split("\n")[first-1:span["last"]]):
            span.update(first_column=len(before.rsplit("\n", 1)[-1]) + 1,
                        last_column=len((before + quote).rsplit("\n", 1)[-1]))
        return span

    def encode(value, node):
        if "$ref" in node:
            return encode(value, schema["$defs"][node["$ref"].split("/")[-1]])
        if value is None:
            return None
        if node.get("anyOf"):
            choices = [x for x in node["anyOf"] if x.get("type") != "null"]
            if len(choices) == 1:
                return encode(value, choices[0])
            for choice in choices:
                definition = schema["$defs"][choice["$ref"].split("/")[-1]] if "$ref" in choice else choice
                props = definition.get("properties", {})
                if isinstance(value, dict) and any(isinstance(s, dict) and "const" in s and value.get(k) == s["const"]
                                                   for k, s in props.items()):
                    return encode(value, choice)
            return value
        if isinstance(value, list) and "items" in node:
            return [encode(row, node["items"]) for row in value]
        if not isinstance(value, dict) or "properties" not in node:
            return value
        props = node["properties"]
        if props.get("checks", {}).get("type") == "object" and isinstance(value.get("checks"), list):
            value["checks"] = dict(zip(props["checks"]["properties"], value["checks"], strict=True))
        if "probes" in props and isinstance(value.get("probes"), list):
            value["probes"] = {probe["target"]: probe for probe in value["probes"]}
        if "acceptance_links" in props and "obligations" in value:
            value["acceptance_links"] = value.pop("obligations") or None
        if "open_concern" in props:
            value["open_concern"] = ""
        if "authority" in value and "coverage" in value["authority"] and "open_concern" in props:
            auth = value["authority"]
            for row in auth["coverage"]:
                row["findings"] = [{**value["findings"][p["finding_index"]], "proof": p}
                                   for p in auth["findings"] if p["criterion_id"] == row["criterion_id"]]
        if props.get("clauses", {}).get("type") == "object" and isinstance(value.get("clauses"), list):
            value["clauses"] = {slot: [r for r in value["clauses"] if r["requirement_id"] == cid]
                                for slot, cid in guide["requirements"].items()}
        for field in ("criteria", "coverage", "reviewed_requirements", "bindings", "mappings", "dispositions", "claims"):
            if field not in props or props[field].get("type") != "object" or not isinstance(value.get(field), list):
                continue
            table = {}
            for row in value[field]:
                if field in {"criteria", "coverage"}:
                    name, ident = "criteria", row["criterion_id"]
                elif field == "reviewed_requirements":
                    name, ident, row = "requirements", row, True
                elif field == "bindings":
                    name, ident = "check_bindings", [row["target"], row["task_id"], row["index"]]
                    row["producers"] = [p["index"] for p in row["producers"]] if row["task_id"] else []
                elif field == "mappings":
                    name, ident = "preview_actions", [row["source_preview_hash"], row["previous_index"]]
                elif field == "dispositions":
                    name, ident = "prior_findings", row["finding_hash"]
                else:
                    name, ident = "claims", row["claim_id"]
                pos = next((k for k,v in guide[name].items() if v == ident), None)
                if pos:
                    table[pos] = row
            value[field] = table
        if "quote_lines" in props and "concerns" in props:
            value["quote_lines"] = selection((sources or {}).get(value["source"], {}).get("text", ""), value["quote"])
        if "source_lines" in props and "source_quote" in value:
            criterion = next((r for r in criteria if r["id"] == value["criterion_id"]), {})
            method = (sources or {}).get(value.get("method_source"), {})
            for field, text in (("source", criterion.get("statement", "")), ("method", method.get("text", ""))):
                value[field + "_lines"] = selection(text, value.get(field + "_quote", ""))
        if "witnesses" in props:
            value["witnesses"] = [w for w, ref in guide["execution_witnesses"].items() if ref in value["reason"]]
            for w in value["witnesses"]:
                value["reason"] = value["reason"].replace("[observation:" + guide["execution_witnesses"][w] + "]", "")
        if "unregistered_capability" in props:
            value["unregistered_capability"] = None
        for field, group in (("observation_refs", "observations"), ("evidence_refs", "observations"),
                             ("goal_ids", "criterion_references"),
                             ("preserve_ids", "criterion_references"), ("criterion_id", "criterion_references"),
                             ("previous_id", "previous_observations")):
            if field not in props or field not in value or group not in guide:
                continue
            inverse = {v: k for k, v in guide[group].items()}
            if "enum" in props[field].get("items", {}):
                value[field] = [inverse.get(k,k) for k in value[field]]
            elif "enum" in props[field]:
                value[field] = inverse.get(value[field],value[field])
        return {k: encode(v, props[k]) for k, v in value.items() if k in props}

    return encode(deepcopy(response), schema)
