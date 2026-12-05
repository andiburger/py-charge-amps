import configparser
import getpass
import os
from dotenv import load_dotenv
from utils.utils import (
    encrypt,
    get_or_create_encryption_key,
    parse_price_value,
    resolve_config_paths,
)

DEFAULT_BASE_URL = "https://eapi.charge.space"


def prompt_cfg_interactive():
    """
    Prompts the user for configuration details interactively and saves them to a cfg.ini file.
    """
    print("📦 Let's create your cfg.ini configuration file!\n")

    config = configparser.ConfigParser()
    config.optionxform = str
    load_dotenv()
    _, default_path = resolve_config_paths()

    print("🔐 USERDATA section:")
    email = input("Enter your email address: ").strip()
    password = getpass.getpass("Enter your password (hidden): ").strip()
    api_key = getpass.getpass("Enter your API key (hidden): ").strip()

    key = get_or_create_encryption_key()

    config["USERDATA"] = {
        "email": encrypt(email, key) if email else "None",
        "password": encrypt(password, key) if password else "None",
        "apiKey": encrypt(api_key, key) if api_key else "None",
    }

    print("\n⚙️ GENERAL section:")
    base_url = input(
        f"Enter base URL [default: {DEFAULT_BASE_URL}]: "
    ).strip() or DEFAULT_BASE_URL
    while not base_url.startswith(("http://", "https://")):
        base_url = input(
            "❗ Please enter a valid base URL (must start with http/https): "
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
                "❗ Please enter a numeric value for price per kWh (in cents): "
            ).strip()

    config["GENERAL"] = {"baseUrl": base_url, "pricekWh": price_val}

    path = input(
        f"\n📁 Where to save the config? [default: {default_path}]: "
    ).strip() or default_path

    cfg_dir = os.path.dirname(os.path.abspath(path))
    if cfg_dir:
        os.makedirs(cfg_dir, exist_ok=True)

    with open(path, "w", encoding="utf-8") as configfile:
        config.write(configfile)

    print(f"\n✅ Configuration saved to {path}")


if __name__ == "__main__":
    prompt_cfg_interactive()
