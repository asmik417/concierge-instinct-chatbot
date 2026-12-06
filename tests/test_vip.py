"""Phase 1: VIP matching by address / domain only."""

from concierge.skills.email.vip import VipMatcher, load_vip_matcher

M = VipMatcher([
    {"match": "domain", "value": "bigbank.example"},
    {"match": "email", "value": "Chairman@Board.example"},
])


def test_exact_email_case_insensitive():
    assert M.is_vip("chairman@board.example")
    assert M.is_vip("  CHAIRMAN@BOARD.EXAMPLE ")


def test_domain_and_subdomain():
    assert M.is_vip("anyone@bigbank.example")
    assert M.is_vip("loans@corp.bigbank.example")


def test_lookalike_domains_are_not_vip():
    assert not M.is_vip("x@notbigbank.example")
    assert not M.is_vip("x@bigbank.example.evil.example")


def test_display_name_is_ignored():
    # "Chairman <chairman.office.mail@gmail.com>" is not the chairman
    assert not M.is_vip("chairman.office.mail@gmail.com")


def test_empty_or_bad_address():
    assert not M.is_vip("")
    assert not M.is_vip(None)
    assert not M.is_vip("no-at-sign")


async def test_inactive_entries_are_ignored(fake_db, vips):
    matcher = await load_vip_matcher(fake_db)
    assert matcher.is_vip("a@bigbank.example")
    assert not matcher.is_vip("inactive.vip@example.com")
