from flask import Flask, render_template, request, send_file, jsonify
from chargeampsclient import Client
from chargeampscfgparser import ChargeAmpsCfgParser
from xlsxresultwriter import XlsxResult
from datetime import datetime
from utils.utils import get_or_create_encryption_key, decrypt, encrypt
import configparser
import os
from dotenv import load_dotenv

env_path = os.getenv("ENV_PATH", "/data/.env")
load_dotenv(env_path)
CFG_PATH = os.path.join(os.path.dirname(env_path), "cfg.ini")

app = Flask(__name__)


@app.route("/", methods=["GET", "POST"])
async def index():
    global myclient
    key = get_or_create_encryption_key()
    if request.method == "POST":
        rfid = request.form["rfid"]
        start_date = datetime.strptime(request.form["start_date"], "%Y-%m-%d")
        end_date = datetime.strptime(request.form["end_date"], "%Y-%m-%d")
        print(f"RFID: {rfid}, Start: {start_date}, End: {end_date}")
        cfgParser = ChargeAmpsCfgParser(CFG_PATH)
        userData = cfgParser.get_user_data()
        general_data = cfgParser.get_general_data()
        myclient = Client(decrypt(userData["email"], key),
                          decrypt(userData["password"], key),
                          userData["apiKey"], general_data["baseUrl"])
        await myclient.init_session()
        chargePoints = await myclient.get_chargepoints()
        if chargePoints:
            chargePoint = chargePoints[0]
            connector_id = 1
            charging_sessions = await myclient.get_rfid_chargingsessions(
                charge_point_id=chargePoint.id,
                connector_id=connector_id,
                rfid=rfid,
                start_time=start_date,
                end_time=end_date)
            result_writer = XlsxResult()
            output = result_writer.gen_output_file(charging_sessions,
                                                   general_data["pricekWh"])
            await myclient.close_session()
            return send_file(
                output,
                as_attachment=True,
                download_name=f"charging_sessions_{start_date.strftime('%Y-%m-%d')}_to_{end_date.strftime('%Y-%m-%d')}.xlsx",
                mimetype=
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            )
    return render_template("index.html")


@app.route("/get_rfid_tags", methods=["POST"])
async def get_rfid_tags():
    key = get_or_create_encryption_key()
    cfgParser = ChargeAmpsCfgParser(CFG_PATH)
    userData = cfgParser.get_user_data()
    general_data = cfgParser.get_general_data()
    myclient = Client(decrypt(userData["email"], key),
                      decrypt(userData["password"], key), userData["apiKey"],
                      general_data["baseUrl"])
    await myclient.init_session()
    chargePoints = await myclient.get_chargepoints()
    if chargePoints:
        chargePoint = chargePoints[0]
        rfid_tags = await myclient.get_registered_rfid_tags(chargePoint.id)
        await myclient.close_session()
        return jsonify({"tags": rfid_tags})
    await myclient.close_session()
    return jsonify({"error": "No charge points found."})


@app.route("/config", methods=["GET"])
def show_config_form():
    return render_template("config.html")


@app.route("/generate_cfg", methods=["POST"])
def generate_cfg():
    email = request.form["email"]
    password = request.form["password"]
    api_key = request.form["api_key"]

    key = get_or_create_encryption_key()
    encrypted_email = encrypt(email, key)
    encrypted_password = encrypt(password, key)

    config = configparser.ConfigParser()
    config["USERDATA"] = {
        "email": encrypted_email,
        "password": encrypted_password,
        "apiKey": api_key
    }
    config["GENERAL"] = {
        "baseUrl": "https://eapi.charge.space",
        "pricekWh": "27.43"  # Example price per kWh
    }

    with open(CFG_PATH, "w") as configfile:
        config.write(configfile)

    return "✅ cfg.ini was created successfully!"


if __name__ == "__main__":
    app.run(debug=True)
