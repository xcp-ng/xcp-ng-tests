from pathlib import Path

def make_postinstall_script() -> str:

    from data import TEST_SSH_PUBKEY

    # The template is filled in with str.format(): {NAME} gets replaced, and other braces must be doubled
    postinstall = (Path(__file__).parent / "templates" / "postinstall.sh").read_text()
    return postinstall.format(TEST_SSH_PUBKEY=TEST_SSH_PUBKEY)
