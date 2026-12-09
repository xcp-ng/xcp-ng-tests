from pathlib import Path

def make_postinstall_script() -> str:

    from data import TEST_SSH_PUBKEY

    postinstall = (Path(__file__).parent / "postinstall.sh").read_text()
    return postinstall.format(TEST_SSH_PUBKEY=TEST_SSH_PUBKEY)
