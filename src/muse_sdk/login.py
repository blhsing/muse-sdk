"""Interactive native Muse sign-in."""
import os

from .auth import CONFIG_DIR
from .errors import AuthError


def login(dest=None, verify=None, log=print,
          proxy=None, config_dir=CONFIG_DIR,
          contact_point=None, code_prompt=None, choose=None):
    """Return the saved path, reserved count, source and optional status."""
    from .native_auth import (NativeAuthAPI, default_native_path,
                              load_native_credentials,
                              save_native_credentials)

    destination = dest or default_native_path(config_dir)
    if contact_point is None:
        try:
            contact_point = input(
                "Muse account email or phone (include country code): ")
        except EOFError:
            raise AuthError("Muse sign-in needs a terminal email or phone") from None
    saved = {}
    if os.path.isfile(destination):
        try:
            saved = load_native_credentials(destination)
        except AuthError:
            saved = {}
    credentials = NativeAuthAPI(
        config_dir, proxy=proxy, datr=saved.get("datr")).authenticate(
            contact_point,
            code_prompt=code_prompt,
            choose=choose,
            id_for_aymh=saved.get("id_for_aymh") or saved.get("datr"))
    destination = save_native_credentials(destination, credentials)
    log(f"Saved Muse SDK native sign-in to {destination}.")
    status = _verify(verify, log) if verify is not None else None
    return destination, 0, "Muse SDK native sign-in", status



def _verify(verify, log):
    if verify is None:
        return None
    log("Verifying the login against muse.ai...")
    status = verify()
    log("Login verified.")
    return status


def logout(config_dir=CONFIG_DIR, log=print):
    from .native_auth import default_native_path

    try:
        os.remove(default_native_path(config_dir))
    except FileNotFoundError:
        log("No default Muse sign-in found.")
    else:
        log("Removed the default Muse sign-in.")
