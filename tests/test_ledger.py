import pytest

from sync.ledger import Ledger

NOW = 1_000_000


@pytest.fixture
def led(aws):
    return Ledger("ledger", lease_seconds=600, max_attempts=5, resource=aws["ddb"])


def item(led, key="k"):
    return led.table.get_item(Key={"s3Key": key})["Item"]


def seed(led, key="k", **kw):
    base = {"s3Key": key, "etag": "e1", "status": "PENDING", "attempts": 0, "leaseUntil": 0, "size": 1}
    base.update(kw)
    led.table.put_item(Item=base)
    return base


def test_claim_new_item(led):
    c = led.claim("k", "e1", 10, None, now=NOW)
    assert c.claimed and c.attempts == 0
    it = item(led)
    assert it["status"] == "IN_PROGRESS" and it["leaseUntil"] == NOW + 600 and it["etag"] == "e1"


def test_same_etag_active_lease_is_busy(led):
    led.claim("k", "e1", 10, None, now=NOW)
    assert not led.claim("k", "e1", 10, item(led), now=NOW + 10).claimed


def test_new_etag_does_not_take_over_unexpired_in_progress(led):
    led.claim("k", "e1", 10, None, now=NOW)
    assert not led.claim("k", "e2", 10, item(led), now=NOW + 10).claimed
    assert item(led)["etag"] == "e1"


def test_new_etag_takes_over_expired_lease_and_done(led):
    led.claim("k", "e1", 10, None, now=NOW)
    assert led.claim("k", "e2", 10, item(led), now=NOW + 601).claimed
    seed(led, "d", status="DONE", etag="e1")
    assert led.claim("d", "e2", 10, item(led, "d"), now=NOW).claimed


def test_stale_lease_reclaim_keeps_attempts(led):
    seed(led, status="IN_PROGRESS", attempts=2, leaseUntil=NOW - 1)
    c = led.claim("k", "e1", 10, item(led), now=NOW)
    assert c.claimed and c.attempts == 2


def test_done_same_etag_not_claimable(led):
    seed(led, status="DONE")
    assert not led.claim("k", "e1", 10, item(led), now=NOW).claimed


def test_permanent_failure_not_claimed_unless_etag_changes(led):
    seed(led, status="FAILED", attempts=5)
    assert not led.claim("k", "e1", 10, item(led), now=NOW).claimed
    c = led.claim("k", "e2", 10, item(led), now=NOW)
    assert c.claimed and c.attempts == 0


def test_etag_change_resets_attempts(led):
    seed(led, attempts=3, lastError="boom")
    c = led.claim("k", "e2", 10, item(led), now=NOW)
    assert c.attempts == 0 and item(led)["attempts"] == 0 and "lastError" not in item(led)


def test_mark_done_is_conditional(led):
    led.claim("k", "e1", 10, None, now=NOW)
    assert led.mark_done("k", "e1", "v1", "sp1", "t", 10, now=NOW)
    it = item(led)
    assert it["status"] == "DONE" and it["versionId"] == "v1" and it["spItemId"] == "sp1"
    # no longer IN_PROGRESS: second mark_done refuses
    assert not led.mark_done("k", "e1", "v1", "sp1", "t", 10)
    # lost claim: different etag
    led.claim("j", "e1", 1, None, now=NOW)
    led.table.update_item(Key={"s3Key": "j"}, UpdateExpression="SET etag = :n",
                          ExpressionAttributeValues={":n": "e9"})
    assert not led.mark_done("j", "e1", "v", "sp", "t", 1)


def test_release_and_failed(led):
    led.claim("k", "e1", 10, None, now=NOW)
    assert led.release("k", "e1")
    it = item(led)
    assert it["leaseUntil"] == 0 and it["attempts"] == 0 and it["status"] == "PENDING"
    c = led.claim("k", "e1", 10, it, now=NOW)
    assert led.mark_failed("k", "e1", c.attempts + 1, "x" * 1000) is False
    assert item(led)["attempts"] == 1 and len(item(led)["lastError"]) <= 300
    led.claim("k", "e1", 10, item(led), now=NOW)
    assert led.mark_failed("k", "e1", 5, "boom") is True
    assert item(led)["status"] == "FAILED"


def test_batch_get_over_100(led):
    for i in range(150):
        seed(led, f"k{i}")
    got = led.batch_get([f"k{i}" for i in range(150)] + ["missing"])
    assert len(got) == 150


def test_meta(led):
    assert led.get_meta() is None
    led.update_meta(100)
    led.update_meta(200, full_scan_date="2026-01-01", synced=True, cert_warn_date="2026-01-01")
    m = led.get_meta()
    assert m["createdAt"] == 100 and m["lastRunAt"] == 200 and m["lastSyncedAt"] == 200
    assert m["fullScanCompletedDate"] == "2026-01-01" and m["certWarnDate"] == "2026-01-01"
    assert m["s3Key"] == "__meta__"
