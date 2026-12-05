"""Repeat sightings: scrapers run every few hours, so each duplicate or invalid listing is counted only once."""
import pytest
from pymongo.errors import DuplicateKeyError

from core import pipeline
from core.pipeline import LIVE_COLLECTION, SEEN_COLLECTION, STAGING_COLLECTION, link_key


class FakeCollection:
    """Just what the pipeline uses, with the unique indexes of the real collections."""

    def __init__(self, db, name):
        self.database, self.name, self.docs = db, name, []

    def find(self, query, projection=None):
        return [d for d in self.docs if all(d.get(k) == v for k, v in query.items())]

    def insert_one(self, doc):
        unique = "fingerprint" if self.name == STAGING_COLLECTION else "_id"
        if unique in doc and self.find({unique: doc[unique]}):
            raise DuplicateKeyError("duplicate key")
        self.docs.append(dict(doc))


class FakeDb(dict):
    def __missing__(self, name):
        self[name] = FakeCollection(self, name)
        return self[name]


@pytest.fixture(autouse=True)
def no_detector(monkeypatch):
    monkeypatch.setattr(pipeline, "_run_detector", lambda c, d: [{**x, "scam_score": 5.0, "decision": "clear"} for x in c])


@pytest.fixture
def db():
    return FakeDb()


def job(link="https://a.example/jobs/1", **extra):
    return {"name": "SWE Intern", "company": "Acme", "summary": "Build things", "location": "Pune", "link": link, **extra}


def push(db, *items, **options):
    stats = pipeline.push_to_pipeline([dict(i) for i in items], "github", db[STAGING_COLLECTION], **options)
    return {k: stats[k] for k in ("saved", "duplicate", "rejected", "errors", "seen")}


def counts(saved=0, duplicate=0, rejected=0, errors=0, seen=0):
    return {"saved": saved, "duplicate": duplicate, "rejected": rejected, "errors": errors, "seen": seen}


def test_the_same_listing_scraped_again_is_never_a_duplicate(db):
    assert push(db, job()) == counts(saved=1)
    for _ in range(3):
        assert push(db, job()) == counts(seen=1)
    assert db[SEEN_COLLECTION].docs == []


def test_the_same_job_at_another_link_is_a_duplicate_once(db):
    push(db, job())
    other = job("https://b.example/jobs/9")
    assert push(db, other) == counts(duplicate=1)
    assert push(db, other) == counts(seen=1)
    assert push(db, job("https://c.example/jobs/3")) == counts(duplicate=1)


def test_an_approved_listing_that_left_staging_is_still_recognised(db):
    db[LIVE_COLLECTION].docs.append({"fingerprint": pipeline.generate_fingerprint("Acme", "SWE Intern", "Pune"),
                                     "applyLink": "https://a.example/jobs/1"})
    assert push(db, job()) == counts(seen=1)


def test_a_job_listed_twice_in_one_batch_is_stored_once(db):
    assert push(db, job(), job()) == counts(saved=1, seen=1)
    assert len(db[STAGING_COLLECTION].docs) == 1


def test_the_same_job_at_two_links_in_one_batch(db):
    first, second = job(), job("https://b.example/jobs/9")
    assert push(db, first, second) == counts(saved=1, duplicate=1)
    assert push(db, first, second) == counts(seen=2)


def test_a_listing_stored_by_another_run_meanwhile_is_not_an_error(db, monkeypatch):
    def detector(candidates, detail):  # another run saves the same job while this one is scoring
        db[STAGING_COLLECTION].insert_one({"fingerprint": candidates[0]["fingerprint"], "applyLink": candidates[0]["applyLink"]})
        return [{**c, "scam_score": 5.0, "decision": "clear"} for c in candidates]

    monkeypatch.setattr(pipeline, "_run_detector", detector)
    assert push(db, job()) == counts(seen=1)


@pytest.mark.parametrize("broken", [job(summary=""), job("not-a-url")])
def test_an_invalid_listing_is_counted_once(db, broken):
    assert push(db, broken, broken) == counts(rejected=1, seen=1)
    assert push(db, broken) == counts(seen=1)
    assert push(db, {**broken, "name": "Another Intern"}) == counts(rejected=1)


def test_an_invalid_listing_that_gets_fixed_is_saved(db):
    push(db, job(summary=""))
    assert push(db, job()) == counts(saved=1)


def test_count_once_off_reports_every_time_and_records_nothing(db):
    push(db, job())
    other = job("https://b.example/jobs/9")
    for _ in range(2):
        assert push(db, other, count_once=False) == counts(duplicate=1)
        assert push(db, job(summary=""), count_once=False) == counts(rejected=1)
    assert db[SEEN_COLLECTION].docs == []


@pytest.mark.parametrize("a,b", [
    ("https://www.naukri.com/job-listings-x-120000000001?src=jobsearch&sid=111",
     "https://www.naukri.com/job-listings-x-120000000001?src=cluster&sid=222&xp=3"),
    ("https://www.indeed.com/rc/clk?jk=abc&bb=1&xkcb=2", "https://indeed.com/rc/clk?xkcb=9&jk=abc"),
    ("https://boards.example/j/1?utm_source=x&gh_jid=5", "https://boards.example/j/1/?gh_jid=5&fbclid=z"),
])
def test_tracking_parameters_do_not_make_a_new_link(a, b):
    assert link_key(a) == link_key(b)


@pytest.mark.parametrize("a,b", [
    ("https://boards.example/j?gh_jid=1", "https://boards.example/j?gh_jid=2"),
    ("https://www.indeed.com/viewjob?jk=abc", "https://www.indeed.com/viewjob?jk=def"),
    ("https://x.example/careers#/job/1", "https://x.example/careers#/job/2"),
    ("https://x.example/jobs/AbC", "https://x.example/jobs/abc"),
    ("mailto:hr@a.example", "mailto:hr@b.example"),
])
def test_what_identifies_a_job_is_kept(a, b):
    assert link_key(a) != link_key(b)


@pytest.mark.parametrize("link", ["", None, "not-a-url", "http://[broken"])
def test_odd_links_do_not_crash(link):
    assert isinstance(link_key(link), str)


def test_checking_without_storing_still_does_no_deduplication():
    result = pipeline.evaluate_internships([job(), job()], source="web")
    assert [r["outcome"] for r in result["results"]] == ["scored", "scored"]
