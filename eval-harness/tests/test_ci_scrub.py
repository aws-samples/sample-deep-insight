"""ci_scrub.py: the account ID leaves text files, binaries are untouched."""
import pytest

import ci_scrub

ACCOUNT = "111122223333"


def test_replaces_the_account_in_text_files_only(tmp_path):
    (tmp_path / "run").mkdir()
    (tmp_path / "run" / "config.json").write_text(f'{{"runtime_arn": "arn:aws:bedrock-agentcore:us-west-2:{ACCOUNT}:runtime/x"}}')
    (tmp_path / "run" / "events.jsonl").write_text(f"s3://deep-insight-logs-us-west-2-{ACCOUNT}/a\n")
    (tmp_path / "run" / "clean.txt").write_text("nothing here")
    binary = bytes([0x50, 0x4B, 0x03, 0x04, 0xFF, 0xFE]) + ACCOUNT.encode()
    (tmp_path / "run" / "report.docx").write_bytes(binary)

    assert ci_scrub.scrub([tmp_path / "run"], ACCOUNT) == 2
    assert ACCOUNT not in (tmp_path / "run" / "config.json").read_text()
    assert "<aws-account-id>" in (tmp_path / "run" / "events.jsonl").read_text()
    assert (tmp_path / "run" / "report.docx").read_bytes() == binary


@pytest.mark.parametrize("bad", ["", "1234", "abcdefghijkl", None])
def test_refuses_a_value_that_is_not_an_account_id(tmp_path, bad):
    with pytest.raises(SystemExit):
        ci_scrub.scrub([tmp_path], bad)
