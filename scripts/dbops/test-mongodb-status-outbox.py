#!/usr/bin/env python3
"""Exercise the exact MongoDB Status Outbox block on synthetic fixtures."""
import argparse
from pathlib import Path
import re
import subprocess


parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--container", help="Owned authenticated MongoDB CI fixture")
parser.add_argument("--owner", help="Expected label of the owned CI fixture")
args = parser.parse_args()

workflow = (Path(__file__).resolve().parents[2] / ".github/workflows/db-ops.yml").read_text()
job = workflow.split("\n  mongodb-status:\n", 1)[1]
block = job.split("            function readMongoOutboxSource() {", 1)[1]
block = "function readMongoOutboxSource() {" + block.split(
    '            print("Retirement candidate collection statistics:")', 1
)[0]
block = re.sub(r"^ {12}", "", block, flags=re.MULTILINE)
runner = """
const assert = require("assert/strict")
function readOutboxReport(targetDB, auditFrom = null) {
  let report
  const print = () => {}
  const printjson = value => { report = value }
""" + block + """
  return report
}
"""

if args.container:
    if not (re.fullmatch(r"[0-9a-f]{64}", args.container)
            and re.fullmatch(r"[a-z0-9]{8,24}", args.owner or "")):
        parser.error("an exact owned CI fixture container and owner are required")
    owner = subprocess.check_output(
        ["docker", "inspect", "--format", '{{index .Config.Labels "qs.mongo-metadata.fixture"}}', args.container],
        text=True,
    ).strip()
    if owner != args.owner:
        parser.error("the CI fixture owner does not match its label")
    script = runner + """
const admin = db.getSiblingDB("admin")
const auth = admin.auth(process.env.MONGO_INITDB_ROOT_USERNAME, process.env.MONGO_INITDB_ROOT_PASSWORD)
assert(auth === 1 || auth.ok === 1)
assert.equal(admin.runCommand({hello: 1}).isWritablePrimary, true)
const fixture = db.getSiblingDB("f06_status_outbox_fixture")
const original = "rm_outbox"
const history = "qs_rm_outbox_history"
assert.equal(fixture.getCollectionInfos().length, 0)
const payload = [
  {producer: "qs", destination: "ai", event_type: "answersheet.submitted", state: "pending", attempt_count: 1},
  {producer: "ai", destination: "qs", event_type: "fixture.unexpected", state: "held", attempt_count: 2},
  {producer: "qs", destination: "ai", event_type: "interpretation.retry.requested", state: "published",
    created_at: new Date("2026-01-02T00:00:00Z")}
]
fixture.getCollection(original).insertMany(payload)
const before = readOutboxReport(fixture, new Date("2026-01-01T00:00:00Z"))
assert.equal(before.source_collection, original)
assert.equal(before.rows.length, 3)
// mongosh can return arrays from a different JavaScript execution context.
assert.equal(JSON.stringify(before.unexpected_active_event_types), '["fixture.unexpected"]')
assert.equal(fixture.getCollection(original).renameCollection(history).ok, 1)
const after = readOutboxReport(fixture, new Date("2026-01-01T00:00:00Z"))
assert.equal(after.source_collection, history)
assert.equal(EJSON.stringify(before.rows), EJSON.stringify(after.rows))
assert.equal(JSON.stringify(before.unexpected_active_event_types), JSON.stringify(after.unexpected_active_event_types))
console.log("MongoDB Status native Outbox: original and archive match")
function expectRefused(pattern) {
  let error
  try {
    readOutboxReport(fixture)
  } catch (caught) {
    error = caught
  }
  assert.match(error?.message ?? "", pattern)
}
assert.equal(fixture.runCommand({create: original}).ok, 1)
expectRefused(/exactly one physical source/)
assert.equal(fixture.runCommand({drop: original}).ok, 1)
assert.equal(fixture.runCommand({drop: history}).ok, 1)
expectRefused(/exactly one physical source/)
assert.equal(fixture.runCommand({create: "fixture_source"}).ok, 1)
assert.equal(fixture.runCommand({create: original, viewOn: "fixture_source", pipeline: []}).ok, 1)
expectRefused(/not a physical collection/)
assert.equal(fixture.runCommand({dropDatabase: 1}).ok, 1)
console.log("MongoDB Status native Outbox: original, archive, both, absent, view")
"""
    subprocess.run(
        ["docker", "exec", "-i", args.container, "mongosh", "--quiet", "--file", "/dev/stdin"],
        input=script, text=True, check=True,
    )
else:
    if args.owner:
        parser.error("--owner requires --container")
    script = runner + """
const EJSON = {serialize: raw => ({$binary: raw})}
const original = {name: "rm_outbox", type: "collection", info: {uuid: {
  subType: "04", base64: "EAAAABAAAAAQAAAAEAAAAA=="
}}}
const history = {...original, name: "qs_rm_outbox_history"}
const replaced = {...original, info: {uuid: {subType: "04", base64: "EAAAABAAAAAQAAAAEAAAAB=="}}}
function fixture(first, last, denial) {
  let lookups = 0
  return {
    getCollectionInfos(filter) {
      assert.deepEqual(filter.name.$in, [original.name, history.name])
      if (denial) throw denial
      return lookups++ === 0 ? first : last
    },
    getCollection(name) {
      assert.equal(name, first[0].name)
      return {
        aggregate: () => ({toArray: () => [{records: 1}]}),
        distinct: () => ["fixture.unexpected"]
      }
    }
  }
}
assert.equal(readOutboxReport(fixture([original], [original])).source_collection, original.name)
assert.equal(readOutboxReport(fixture([history], [history])).source_collection, history.name)
assert.throws(() => readOutboxReport(fixture([], [])), /exactly one physical source/)
assert.throws(() => readOutboxReport(fixture([original, history], [])), /exactly one physical source/)
assert.throws(() => readOutboxReport(fixture([{...history, type: "view"}], [])), /not a physical collection/)
assert.throws(() => readOutboxReport(fixture([{...history, info: {uuid: {subType: "04", base64: "x"}}}], [])), /valid UUID/)
assert.throws(() => readOutboxReport(fixture([original], [history])), /source changed/)
assert.throws(() => readOutboxReport(fixture([original], [replaced])), /source changed/)
const denied = Object.assign(new Error("fixture unauthorized"), {code: 13})
assert.throws(() => readOutboxReport(fixture([], [], denied)), error => error === denied)
console.log("MongoDB Status Outbox selector: 9 synthetic cases passed")
"""
    subprocess.run(["node", "-"], input=script, text=True, check=True)
