"""Local keygen + Meta setup guide for the WhatsApp ordering Flow (Phase 2).

This script does **no** live Meta calls and never reads existing secrets. It:

1. generates a fresh RSA-2048 keypair locally,
2. prints the **public** key PEM (upload to Meta as the business encryption public key),
3. prints the **private** key PEM, or (with ``--store-secret``) writes it to Secrets Manager
   ``sg/notification-service/flow-keys`` as ``{"private_key_pem": "..."}`` using your current AWS
   credentials,
4. prints the exact ``curl`` / Graph API steps to upload the public key, create the Flow from
   ``flows/order_flow.json``, set the endpoint URI and publish.

Run: ``uv run python scripts/flow_setup.py`` (add ``--store-secret`` to write the private key).

Keep the private key secret. Never commit it.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

_ROOT = Path(__file__).resolve().parents[1]
FLOW_JSON = _ROOT / "flows" / "order_flow.json"
SECRET_NAME = "sg/notification-service/flow-keys"
ENDPOINT_URI = "https://notify.sgtvl.rest/flows/order"


def generate_keypair() -> tuple[bytes, bytes]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    public_pem = key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    return private_pem, public_pem


def store_secret(private_pem: bytes, region: str | None) -> str:
    import boto3  # type: ignore[import-untyped]

    client = boto3.client("secretsmanager", region_name=region)
    value = json.dumps({"private_key_pem": private_pem.decode()})
    try:
        client.create_secret(Name=SECRET_NAME, SecretString=value)
        return f"created secret {SECRET_NAME}"
    except client.exceptions.ResourceExistsException:
        client.put_secret_value(SecretId=SECRET_NAME, SecretString=value)
        return f"updated secret {SECRET_NAME}"


def print_meta_steps(public_pem: bytes) -> None:
    waba = "<WABA_ID>"
    phone_id = "<PHONE_NUMBER_ID>"
    token = "$META_TOKEN"
    public_escaped = public_pem.decode().replace("\n", "\\n")
    print("\n================ Meta setup steps (run yourself; needs a Meta token) ============\n")
    print("Prereqs: export META_TOKEN=<system-user token with whatsapp_business_management>.")
    print("         WABA_ID and PHONE_NUMBER_ID from your WhatsApp Business account.\n")
    enc_path = f"{phone_id}/whatsapp_business_encryption"
    print("1) Upload the business public key (binds it to the phone number):\n")
    print(
        f"   curl -X POST 'https://graph.facebook.com/v21.0/{enc_path}' \\\n"
        f"     -H 'Authorization: Bearer {token}' \\\n"
        f"     --data-urlencode 'business_public_key={public_escaped}'\n"
    )
    print(
        f"   Verify:  curl 'https://graph.facebook.com/v21.0/{enc_path}' "
        f"-H 'Authorization: Bearer {token}'\n"
    )
    print("2) Create the Flow and upload the Flow JSON:\n")
    print(
        f"   curl -X POST 'https://graph.facebook.com/v21.0/{waba}/flows' \\\n"
        f"     -H 'Authorization: Bearer {token}' \\\n"
        "     -F 'name=SG takeaway ordering' \\\n"
        "     -F 'categories=[\"OTHER\"]' \\\n"
        f"     -F 'flow_json=@{FLOW_JSON};type=application/json' \\\n"
        "     -F 'publish=false'\n"
    )
    print("   -> returns {\"id\": \"<FLOW_ID>\"}. Keep FLOW_ID.\n")
    print("3) Set the endpoint URI on the Flow:\n")
    print(
        "   curl -X POST 'https://graph.facebook.com/v21.0/<FLOW_ID>' \\\n"
        f"     -H 'Authorization: Bearer {token}' \\\n"
        f"     -F 'endpoint_uri={ENDPOINT_URI}'\n"
    )
    print("4) Health-check and publish (ping must succeed against the live endpoint first):\n")
    print(
        "   curl -X POST 'https://graph.facebook.com/v21.0/<FLOW_ID>/publish' \\\n"
        f"     -H 'Authorization: Bearer {token}'\n"
    )
    print("5) Set env/secret for notification-service:\n")
    print(f"   - secret {SECRET_NAME} = the PRIVATE key printed above (or use --store-secret)")
    print("   - SG_ORDER_FLOW_ID        = <FLOW_ID>   (CDK context orderFlowId, or env on the fn)")
    print("   - SG_ORDER_ONLINE_URL     = https://orders.sgtvl.rest")
    print("   - orderOnlineExecuteApiArn (CDK param)  = order-service output OnlineExecuteApiArn\n")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--store-secret",
        action="store_true",
        help=f"write the private key to Secrets Manager {SECRET_NAME} (uses your AWS creds)",
    )
    parser.add_argument("--region", default=None, help="AWS region for --store-secret")
    args = parser.parse_args()

    private_pem, public_pem = generate_keypair()

    print("================ Business PUBLIC key (upload to Meta) ================\n")
    print(public_pem.decode())

    if args.store_secret:
        print("================ Storing PRIVATE key in Secrets Manager ================\n")
        print(store_secret(private_pem, args.region) + "\n")
    else:
        print("================ PRIVATE key (store in Secrets Manager; never commit) ========\n")
        print(private_pem.decode())
        print(
            f"Store it as JSON under {SECRET_NAME}:\n"
            f"  {{\"private_key_pem\": \"<the PEM above, newlines preserved>\"}}\n"
            "or re-run with --store-secret to write it with your current AWS credentials.\n"
        )

    print_meta_steps(public_pem)


if __name__ == "__main__":
    main()
