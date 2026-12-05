import configparser
import getpass
from io import StringIO
from dotenv import load_dotenv
from utils.utils import (
    atomic_write_text,
    encrypt,
    get_or_create_encryption_key,
    parse_price_value,
    resolve_config_paths,
    validate_base_url,
)

DEFAULT_BASE_URL = "https://eapi.charge.space"


def prompt_cfg_interactive():
    """
    Prompts the user for configuration details interactively and saves them atomically to a cfg.ini file.
    """
    print("📦 Let's create your cfg.ini configuration file!\n")

    config = configparser.RawConfigParser()
    config.optionxform = str
    load_dotenv()
    _, default_path = resolve_config_paths()

    print("🔐 USERDATA section:")
    email = input("Enter your email address: ").strip()
    password = getpass.getpass("Enter your password (hidden): ").strip()
    api_key = getpass.getpass("Enter your API key (hidden): ").strip()

    key = get_or_create_encryption_key()

    config.add_section("USERDATA")
    config.set("USERDATA", "email", encrypt(email, key) if email else "None")
    config.set("USERDATA", "password", encrypt(password, key) if password else "None")
    config.set("USERDATA", "apiKey", encrypt(api_key, key) if api_key else "None")

    print("\n⚙️ GENERAL section:")
    raw_url = input(
        f"Enter base URL [default: {DEFAULT_BASE_URL}]: "
    ).strip() or DEFAULT_BASE_URL
    while True:
        try:
            base_url = validate_base_url(raw_url)
            break
        except ValueError:
            raw_url = input(
                "❗ Please enter a valid HTTPS base URL (e.g. https://eapi.charge.space): "
            ).strip() or DEFAULT_BASE_URL

    price_input = input(
        "Enter price per kWh in cents (optional, e.g. 27.43): "
    ).strip()
    price_val = "None"
    if price_input:
        while True:
            try:
                parsed = parse_price_value(price_input)
                if parsed is not None and parsed >= 0:
                    price_val = f"{parsed:.4f}".rstrip("0").rstrip(".")
                    break
            except ValueError:
                pass
            price_input = input(
                "❗ Please enter a numeric value ≥ 0 for price per kWh (in cents): "
            ).strip()

    config.add_section("GENERAL")
    config.set("GENERAL", "baseUrl", base_url)
    config.set("GENERAL", "pricekWh", price_val)

    path = input(
        f"\n📁 Where to save the config? [default: {default_path}]: "
    ).strip() or default_path

    buf = StringIO()
    config.write(buf)
    atomic_write_text(path, buf.getvalue(), mode=0o600)

    print(f"\n✅ Configuration saved to {path}")


if __name__ == "__main__":
    prompt_cfg_interactive()
