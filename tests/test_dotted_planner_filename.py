"""Dotted variant filenames in folder mode.

Real variant name shape: rm2_ddvk_lh.mos.lined.default.ampm.
dailycal.2027.pdf -- many dots, underscores, no spaces. It must
discover, register (baseline), process ink, and upload under its
full dotted stem; a rejected file must say why, not vanish.
"""

from datetime import date

import pymupdf

from boox_planner_sync.webdav import Config, HttpDavClient, planner_stem
from conftest import scribble
from test_multi_planner import FakeDavMulti, make_poller
from test_robustness import FakeResponse, FakeTransport, make_client

NAME = "rm2_ddvk_lh.mos.lined.default.ampm.dailycal.2027.pdf"
STEM = "rm2_ddvk_lh.mos.lined.default.ampm.dailycal.2027"
PATH = f"BooxCalendar/{NAME}"
JAN2 = date(2027, 1, 2)


def test_stem_keeps_all_dots():
    assert planner_stem(PATH) == STEM


def test_folder_mode_registers_and_processes_dotted_name(variant_a, tmp_path):
    base_a, idx_a = variant_a
    fake = FakeDavMulti()
    fake.files[PATH] = (base_a, '"d1"')
    fake.files["BooxCalendar/2027.pdf"] = (base_a, '"x1"')
    lines = []
    poller = make_poller(
        tmp_path, fake, "", planner_dir="BooxCalendar", output_path="BooxCalendar/Extracts"
    )
    poller.log = lines.append
    assert poller.poll_once().initialized
    # Registered under its full dotted path, and the log says so.
    scope = poller.state.data["planners"][PATH]
    assert scope["webdav_etag"] == '"d1"'
    assert f"registered planner (baseline): {PATH}" in lines
    assert poller.poll_once() is None

    new_a = tmp_path / "na.pdf"
    scribble(base_a, new_a, [idx_a["day"][JAN2]])
    fake.files[PATH] = (new_a, '"d2"')
    result = poller.poll_once()
    assert [d.date for d in result.days] == [JAN2]
    assert f"BooxCalendar/Extracts/{STEM}/extracts/2027/01/2027-01-02.pdf" in fake.uploads
    assert f"BooxCalendar/Extracts/{STEM}/ics/2027-01-02.ics" in fake.uploads
    assert f"{STEM}:2027-01-02" in poller.state.data["outbox"]
    assert any(line.startswith(f"processed planner: {PATH}") for line in lines)


def test_http_list_dir_server_href_dotted_name():
    xml = (
        b'<?xml version="1.0"?><d:multistatus xmlns:d="DAV:">'
        b"<d:response><d:href>/remote.php/dav/files/user%40example.com/"
        b"BooxCalendar/</d:href><d:propstat><d:prop><d:resourcetype>"
        b"<d:collection/></d:resourcetype></d:prop></d:propstat></d:response>"
        b"<d:response><d:href>/remote.php/dav/files/user%40example.com/"
        b"BooxCalendar/" + NAME.encode() + b"</d:href><d:propstat><d:prop>"
        b"<d:getcontentlength>2800000</d:getcontentlength><d:resourcetype/>"
        b"</d:prop></d:propstat></d:response></d:multistatus>"
    )
    transport = FakeTransport({"PROPFIND": [FakeResponse(body=xml)]})
    client = make_client(transport, [])
    assert client.list_dir("BooxCalendar") == [PATH]


def test_http_url_quotes_segments_keeps_dots():
    transport = FakeTransport({"HEAD": [FakeResponse(headers={"ETag": '"d1"'})]})
    config = Config(
        webdav_url="https://cloud.example.com/remote.php/dav/files/user%40example.com",
        username="u",
        password="p",
        planner_path="",
        planner_dir="BooxCalendar",
    )
    client = HttpDavClient(config, sleep=lambda _: None, urlopen=transport)
    assert client.etag(PATH) == '"d1"'
    # Dots/underscores are unreserved: the request URL is unchanged.
    assert transport.requests[0].full_url.endswith("/" + PATH)


def test_ignored_reason_logged_and_cleared_on_success(variant_a, tmp_path):
    base_a, _idx_a = variant_a
    memo = tmp_path / "memo.pdf"
    doc = pymupdf.open()
    doc.new_page().insert_text((40, 60), "just a memo, no day pages")
    doc.save(memo)
    doc.close()
    fake = FakeDavMulti()
    fake.files[PATH] = (memo, '"m1"')
    lines = []
    poller = make_poller(
        tmp_path, fake, "", planner_dir="BooxCalendar", output_path="BooxCalendar/Extracts"
    )
    poller.log = lines.append
    assert poller.poll_once() is None
    scope = poller.state.data["planners"][PATH]
    assert scope["ignored_etag"] == '"m1"'
    assert "no dated day pages" in scope["ignored_reason"]
    assert any("ignoring non-planner PDF" in line and PATH in line for line in lines)
    assert any("no dated day pages" in line for line in lines)

    # Same dotted name, now a real planner: registers, marker cleared.
    fake.files[PATH] = (base_a, '"d1"')
    assert poller.poll_once().initialized
    scope = poller.state.data["planners"][PATH]
    assert scope["webdav_etag"] == '"d1"'
    assert "ignored_etag" not in scope and "ignored_reason" not in scope
