"""
Clash of Coins - Auto Claim OWB Token (Base Chain)

Flow (chained):
1. Funder sends ETH → Wallet 1
2. Wallet 1: SIWE init → sign → authenticate → claim OWB
3. Wallet 1: transfer OWB → funder
4. Wallet 1: sweep remaining ETH → Wallet 2 (next new wallet)
5. Wallet 2: same as step 2-4, sweep ETH → Wallet 3...
6. Last wallet: sweep remaining ETH → funder

All new wallets saved to wallets.json immediately on creation.
Proxy support for all HTTP requests.

Usage:
  export FUNDER_PRIVATE_KEY='0x...'
  export CLAIM_COUNT=10
  # optional
  python3 claim.py
"""

import os
import sys
import json
import time
import requests
from datetime import datetime, timezone
from pathlib import Path
from eth_account import Account
from eth_account.messages import encode_defunct
from web3 import Web3
from web3.providers import HTTPProvider
from dotenv import load_dotenv

load_dotenv()

# ============================================================
# CONFIGURATION
# ============================================================
FUNDER_PRIVATE_KEY = os.environ.get("FUNDER_PRIVATE_KEY", "")

RPC_URL = os.environ.get("RPC_URL", "https://mainnet.base.org")
CHAIN_ID = 8453

# Amount of ETH to send from funder → first new wallet
FUND_AMOUNT_ETH = float(os.environ.get("FUND_AMOUNT", "0.0003"))

# OWB Token (ERC-20) on Base
OWB_TOKEN_ADDRESS = "0xef5997c2cf2f6c138196f8a6203afc335206b3c1"

# Claim contract
CLAIM_CONTRACT = "0x98430ECBe49bf6dB549D6F827d95ed7A3625FAeb"
CLAIM_FUNCTION_SELECTOR = "af04d0ce"  # claim(uint256,bytes)

# Privy
PRIVY_APP_ID = "cm2tj674t004hp714qtb6f0zr"
PRIVY_CA_ID = "b3fa2c2f-d944-4009-a234-7bb41fc288ec"
PRIVY_CLIENT = "react-auth:2.0.1"

# API URLs
SIWE_INIT_URL = "https://privy.clashofcoins.com/api/v1/siwe/init"
SIWE_AUTH_URL = "https://privy.clashofcoins.com/api/v1/siwe/authenticate"
REGISTER_URL = "https://api.clashofcoins.com/api/user/"
JOIN_AGENTIC_URL = "https://api.clashofcoins.com/api/agentic/join"
CLAIM_SIG_URL = "https://api.clashofcoins.com/api/agentic/claim-signature"

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux aarch64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/145.0.0.0 Safari/537.36 CrKey/1.54.250320"
)

# Wallets backup file — unique per run with datetime stamp
_run_ts = datetime.now().strftime("%Y%m%d_%H%M%S")
WALLETS_FILE = os.environ.get("WALLETS_FILE", f"wallets_{_run_ts}.json")

# Minimal ERC-20 ABI
ERC20_ABI = json.loads("""[
    {
        "constant": true,
        "inputs": [{"name": "account", "type": "address"}],
        "name": "balanceOf",
        "outputs": [{"name": "", "type": "uint256"}],
        "type": "function"
    },
    {
        "constant": false,
        "inputs": [
            {"name": "to", "type": "address"},
            {"name": "amount", "type": "uint256"}
        ],
        "name": "transfer",
        "outputs": [{"name": "", "type": "bool"}],
        "type": "function"
    },
    {
        "constant": true,
        "inputs": [],
        "name": "decimals",
        "outputs": [{"name": "", "type": "uint8"}],
        "type": "function"
    },
    {
        "constant": true,
        "inputs": [],
        "name": "symbol",
        "outputs": [{"name": "", "type": "string"}],
        "type": "function"
    }
]""")


# ============================================================
# HELPERS
# ============================================================
def log(step: str, msg: str):
    ts = datetime.now().strftime("%H:%M:%S")
    print(f"  [{ts}] [{step}] {msg}")


def get_session() -> requests.Session:
    """Create requests session with optional proxy."""
    session = requests.Session()
    
    return session


def get_web3() -> Web3:
    provider = HTTPProvider(RPC_URL)
    return Web3(provider)


def get_privy_headers() -> dict:
    return {
        "accept": "application/json",
        "content-type": "application/json",
        "origin": "https://clashofcoins.com",
        "referer": "https://clashofcoins.com/",
        "privy-app-id": PRIVY_APP_ID,
        "privy-ca-id": PRIVY_CA_ID,
        "privy-client": PRIVY_CLIENT,
        "user-agent": USER_AGENT,
    }


def get_api_headers(token: str) -> dict:
    return {
        "accept": "*/*",
        "authorization": token,
        "origin": "https://clashofcoins.com",
        "referer": "https://clashofcoins.com/",
        "user-agent": USER_AGENT,
    }


# ============================================================
# WALLET MANAGEMENT
# ============================================================
def load_wallets() -> list:
    """Load wallets from JSON file."""
    path = Path(WALLETS_FILE)
    if path.exists():
        with open(path) as f:
            return json.load(f)
    return []


def save_wallet(wallet_data: dict):
    """Append wallet to JSON file (saves immediately for safety)."""
    wallets = load_wallets()
    wallets.append(wallet_data)
    with open(WALLETS_FILE, "w") as f:
        json.dump(wallets, f, indent=2)
    log("WALLET", f"Saved to {WALLETS_FILE} (total: {len(wallets)} wallets)")


def update_wallet_status(address: str, status: str, txs: dict):
    """Update a wallet's status and tx hashes in the JSON file."""
    wallets = load_wallets()
    for w in wallets:
        if w["address"] == address:
            w["status"] = status
            w["txs"] = txs
            break
    with open(WALLETS_FILE, "w") as f:
        json.dump(wallets, f, indent=2)


def generate_new_wallet() -> tuple:
    """Generate a new Ethereum wallet. Returns (account, private_key, address)."""
    acct = Account.create()
    pk = acct.key.hex()
    address = acct.address
    log("WALLET", f"New wallet: {address}")
    log("WALLET", f"Private key: {pk[:10]}...{pk[-6:]}")
    return acct, pk, address


# ============================================================
# ETH TRANSFER (generic: any source → any target)
# ============================================================
def send_eth(w3: Web3, sender_acct, sender_address: str, target_address: str, amount_wei: int) -> str:
    """Send a specific amount of ETH (in wei) from sender to target."""
    nonce = w3.eth.get_transaction_count(sender_address)

    latest_block = w3.eth.get_block("latest")
    base_fee = latest_block.get("baseFeePerGas", 0)
    max_priority_fee = w3.eth.max_priority_fee
    max_fee = base_fee * 2 + max_priority_fee

    tx = {
        "from": sender_address,
        "to": Web3.to_checksum_address(target_address),
        "value": amount_wei,
        "chainId": CHAIN_ID,
        "nonce": nonce,
        "gas": 21000,
        "maxFeePerGas": max_fee,
        "maxPriorityFeePerGas": max_priority_fee,
        "type": 2,
    }

    signed = w3.eth.account.sign_transaction(tx, private_key=sender_acct.key)
    tx_hash = w3.eth.send_raw_transaction(signed.raw_transaction)
    receipt = w3.eth.wait_for_transaction_receipt(tx_hash, timeout=60)

    if receipt["status"] != 1:
        raise Exception(f"ETH transfer failed! TX: {tx_hash.hex()}")

    return tx_hash.hex()


def sweep_all_eth(w3: Web3, sender_acct, sender_address: str, target_address: str) -> str:
    """Send ALL remaining ETH from sender to target (minus gas cost)."""
    # Small delay to let previous txs settle in the RPC node
    time.sleep(2)

    balance = w3.eth.get_balance(sender_address)
    if balance == 0:
        log("SWEEP", "No ETH left to sweep")
        return ""

    nonce = w3.eth.get_transaction_count(sender_address, "pending")

    latest_block = w3.eth.get_block("latest")
    base_fee = latest_block.get("baseFeePerGas", 0)
    max_priority_fee = w3.eth.max_priority_fee
    max_fee = base_fee * 2 + max_priority_fee

    gas_limit = 21000
    # Calculate actual gas cost with 3x safety margin for L1 data fees on Base
    gas_cost = gas_limit * max_fee * 3
    send_amount = balance - gas_cost

    if send_amount <= 0:
        log("SWEEP", f"Balance too low to sweep ({w3.from_wei(balance, 'ether'):.8f} ETH)")
        return ""

    tx = {
        "from": sender_address,
        "to": Web3.to_checksum_address(target_address),
        "value": send_amount,
        "chainId": CHAIN_ID,
        "nonce": nonce,
        "gas": gas_limit,
        "maxFeePerGas": max_fee,
        "maxPriorityFeePerGas": max_priority_fee,
        "type": 2,
    }

    signed = w3.eth.account.sign_transaction(tx, private_key=sender_acct.key)
    tx_hash = w3.eth.send_raw_transaction(signed.raw_transaction)
    receipt = w3.eth.wait_for_transaction_receipt(tx_hash, timeout=60)

    swept = w3.from_wei(send_amount, "ether")
    status = "✅" if receipt["status"] == 1 else "❌"
    log("SWEEP", f"{status} Swept {swept:.8f} ETH → {target_address[:10]}...{target_address[-6:]}")
    return tx_hash.hex()


# ============================================================
# SIWE INIT
# ============================================================
def siwe_init(session: requests.Session, address: str) -> dict:
    log("SIWE", f"Init for {address}")
    for attempt in range(1, 6):
        resp = session.post(
            SIWE_INIT_URL,
            headers=get_privy_headers(),
            json={"address": address},
            timeout=30,
        )
        if resp.status_code == 200:
            data = resp.json()
            log("SIWE", f"Nonce: {data['nonce'][:20]}...")
            return data
        if resp.status_code == 429:
            wait = 10 * attempt
            log("SIWE", f"⚠️ Rate limited (429), waiting {wait}s... (attempt {attempt}/5)")
            time.sleep(wait)
            continue
        resp.raise_for_status()
    raise Exception("SIWE init failed after 5 retries (429 rate limited)")


# ============================================================
# SIGN SIWE MESSAGE
# ============================================================
def sign_siwe(private_key: str, address: str, nonce: str) -> tuple:
    now = datetime.now(timezone.utc)
    issued_at = now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"

    message = (
        f"clashofcoins.com wants you to sign in with your Ethereum account:\n"
        f"{address}\n"
        f"\n"
        f"By signing, you are proving you own this wallet and logging in. "
        f"This does not initiate a transaction or cost any fees.\n"
        f"\n"
        f"URI: https://clashofcoins.com\n"
        f"Version: 1\n"
        f"Chain ID: {CHAIN_ID}\n"
        f"Nonce: {nonce}\n"
        f"Issued At: {issued_at}\n"
        f"Resources:\n"
        f"- https://privy.io"
    )

    encoded_msg = encode_defunct(text=message)
    signed = Account.sign_message(encoded_msg, private_key=private_key)
    signature = "0x" + signed.signature.hex() if not signed.signature.hex().startswith("0x") else signed.signature.hex()

    log("SIGN", f"Message signed, sig: {signature[:20]}...")
    return message, signature


# ============================================================
# SIWE AUTHENTICATE
# ============================================================
def siwe_authenticate(session: requests.Session, message: str, signature: str) -> dict:
    log("AUTH", "Authenticating with Privy...")
    payload = {
        "message": message,
        "signature": signature,
        "chainId": f"eip155:{CHAIN_ID}",
        "walletClientType": "okx_wallet",
        "connectorType": "injected",
        "mode": "login-or-sign-up",
    }
    resp = session.post(
        SIWE_AUTH_URL,
        headers=get_privy_headers(),
        json=payload,
        timeout=30,
    )
    resp.raise_for_status()
    data = resp.json()

    token = data.get("token", "")
    user_id = data.get("user", {}).get("id", "unknown")
    log("AUTH", f"✅ User: {user_id}")
    log("AUTH", f"Token: {token[:30]}...")
    return data


# ============================================================
# REGISTER USER
# ============================================================
def register_user(session: requests.Session, token: str, identity_token: str) -> dict:
    """
    PUT /api/user/ with {"registrationPage": "agentic"}
    Must be called after SIWE auth to register the user before claiming.
    """
    log("REGISTER", "Registering user...")
    headers = {
        "accept": "*/*",
        "content-type": "application/json",
        "authorization": token,
        "origin": "https://clashofcoins.com",
        "referer": "https://clashofcoins.com/",
        "user-agent": USER_AGENT,
    }
    cookies = {
        "privy-token": token,
        "privy-id-token": identity_token,
        "privy-session": "privy.clashofcoins.com",
    }

    for attempt in range(1, 6):
        resp = session.put(
            REGISTER_URL,
            headers=headers,
            cookies=cookies,
            json={"registrationPage": "agentic"},
            timeout=30,
        )
        if resp.status_code == 200:
            data = resp.json()
            nickname = data.get("nickname", "unknown")
            privy_did = data.get("privyDid", "unknown")
            is_new = data.get("isNew", False)
            log("REGISTER", f"✅ Nickname: {nickname} | New: {is_new} | DID: {privy_did}")
            return data

        # Log error details
        try:
            error_body = resp.text
        except Exception:
            error_body = "(cannot read body)"
        log("REGISTER", f"⚠️ Attempt {attempt}/5 failed: HTTP {resp.status_code}")
        log("REGISTER", f"   Response: {error_body[:200]}")

        if attempt < 5:
            wait = 3
            log("REGISTER", f"   Retrying in {wait}s...")
            time.sleep(wait)

    resp.raise_for_status()
    raise Exception(f"register_user failed after 5 retries (HTTP {resp.status_code})")


# ============================================================
# JOIN AGENTIC
# ============================================================
def join_agentic(session: requests.Session, token: str) -> dict:
    """POST /api/agentic/join - required before claiming."""
    log("JOIN", "Joining agentic...")
    for attempt in range(1, 6):
        resp = session.post(
            JOIN_AGENTIC_URL,
            headers=get_api_headers(token),
            timeout=30,
        )
        if resp.status_code == 200:
            data = resp.json()
            log("JOIN", f"✅ Joined agentic: {data}")
            return data
        
        # Log error details
        try:
            error_body = resp.text
        except Exception:
            error_body = "(cannot read body)"
        log("JOIN", f"⚠️ Attempt {attempt}/5 failed: HTTP {resp.status_code}")
        log("JOIN", f"   Response: {error_body[:200]}")

        if attempt < 5:
            wait = 3 * attempt
            log("JOIN", f"   Retrying in {wait}s...")
            time.sleep(wait)

    resp.raise_for_status()
    raise Exception(f"join_agentic failed after 5 retries (HTTP {resp.status_code})")


# ============================================================
# GET CLAIM SIGNATURE (with retry)
# ============================================================
def get_claim_signature(session: requests.Session, address: str, token: str, max_retries: int = 5) -> dict:
    log("CLAIM", "Getting claim signature...")
    for attempt in range(1, max_retries + 1):
        resp = session.get(
            f"{CLAIM_SIG_URL}?address={address}",
            headers=get_api_headers(token),
            timeout=30,
        )
        if resp.status_code == 200:
            data = resp.json()
            log("CLAIM", f"TS: {data['ts']}, Sig: {data['signature'][:20]}...")
            return data

        # Log error details
        try:
            error_body = resp.text
        except Exception:
            error_body = "(cannot read body)"
        log("CLAIM", f"⚠️ Attempt {attempt}/{max_retries} failed: HTTP {resp.status_code}")
        log("CLAIM", f"   Response: {error_body[:200]}")

        if attempt < max_retries:
            wait = 3 * attempt  # 3s, 6s, 9s, 12s, 15s
            log("CLAIM", f"   Retrying in {wait}s...")
            time.sleep(wait)

    # All retries failed
    raise Exception(f"claim-signature failed after {max_retries} retries (HTTP {resp.status_code}): {error_body[:200]}")


# ============================================================
# SEND CLAIM TX
# ============================================================
def encode_claim_calldata(ts: int, signature: str) -> bytes:
    """ABI encode: claim(uint256 ts, bytes signature) → selector 0xaf04d0ce"""
    sig_hex = signature[2:] if signature.startswith("0x") else signature
    sig_bytes = bytes.fromhex(sig_hex)
    assert len(sig_bytes) == 65, f"Signature must be 65 bytes, got {len(sig_bytes)}"

    selector = bytes.fromhex(CLAIM_FUNCTION_SELECTOR)
    ts_bytes = ts.to_bytes(32, byteorder="big")
    offset_bytes = (64).to_bytes(32, byteorder="big")
    length_bytes = (65).to_bytes(32, byteorder="big")
    sig_padded = sig_bytes + b"\x00" * (96 - len(sig_bytes))

    return selector + ts_bytes + offset_bytes + length_bytes + sig_padded


def send_claim_tx(w3: Web3, acct, address: str, contract_address: str, ts: int, signature: str) -> str:
    log("CLAIM-TX", "Sending claim transaction...")
    calldata = encode_claim_calldata(ts, signature)

    nonce = w3.eth.get_transaction_count(address)

    tx_params = {
        "from": address,
        "to": Web3.to_checksum_address(contract_address),
        "data": calldata,
        "chainId": CHAIN_ID,
        "nonce": nonce,
    }

    try:
        gas_estimate = w3.eth.estimate_gas(tx_params)
        gas_limit = int(gas_estimate * 1.3)
    except Exception as e:
        log("CLAIM-TX", f"Gas estimate failed: {e}, using 200k")
        gas_limit = 200_000

    latest_block = w3.eth.get_block("latest")
    base_fee = latest_block.get("baseFeePerGas", 0)
    max_priority_fee = w3.eth.max_priority_fee
    max_fee = base_fee * 2 + max_priority_fee

    tx = {
        **tx_params,
        "gas": gas_limit,
        "maxFeePerGas": max_fee,
        "maxPriorityFeePerGas": max_priority_fee,
        "type": 2,
    }

    signed = w3.eth.account.sign_transaction(tx, private_key=acct.key)
    tx_hash = w3.eth.send_raw_transaction(signed.raw_transaction)
    receipt = w3.eth.wait_for_transaction_receipt(tx_hash, timeout=120)

    status = "✅" if receipt["status"] == 1 else "❌ FAILED"
    log("CLAIM-TX", f"{status} TX: {tx_hash.hex()}")
    log("CLAIM-TX", f"Gas used: {receipt['gasUsed']}")

    if receipt["status"] != 1:
        raise Exception(f"Claim TX failed! Hash: {tx_hash.hex()}")

    return tx_hash.hex()


# ============================================================
# TRANSFER OWB TOKEN → FUNDER
# ============================================================
def transfer_owb_to_funder(w3: Web3, acct, address: str, funder_address: str) -> str:
    """Transfer all OWB tokens from new wallet → funder wallet."""
    token = w3.eth.contract(
        address=Web3.to_checksum_address(OWB_TOKEN_ADDRESS),
        abi=ERC20_ABI,
    )

    balance = token.functions.balanceOf(Web3.to_checksum_address(address)).call()
    if balance == 0:
        log("TRANSFER", "⚠️ No OWB tokens to transfer")
        return ""

    try:
        decimals = token.functions.decimals().call()
    except Exception:
        decimals = 18

    human_balance = balance / (10 ** decimals)
    log("TRANSFER", f"OWB balance: {human_balance} (raw: {balance})")

    nonce = w3.eth.get_transaction_count(address)

    # Build transfer tx
    tx_data = token.functions.transfer(
        Web3.to_checksum_address(funder_address),
        balance,
    ).build_transaction({
        "from": address,
        "chainId": CHAIN_ID,
        "nonce": nonce,
        "gas": 100_000,
        "maxFeePerGas": 0,
        "maxPriorityFeePerGas": 0,
    })

    # Update gas fees
    latest_block = w3.eth.get_block("latest")
    base_fee = latest_block.get("baseFeePerGas", 0)
    max_priority_fee = w3.eth.max_priority_fee
    max_fee = base_fee * 2 + max_priority_fee

    try:
        gas_estimate = w3.eth.estimate_gas({
            "from": address,
            "to": tx_data["to"],
            "data": tx_data["data"],
        })
        gas_limit = int(gas_estimate * 1.3)
    except Exception:
        gas_limit = 100_000

    tx_data["gas"] = gas_limit
    tx_data["maxFeePerGas"] = max_fee
    tx_data["maxPriorityFeePerGas"] = max_priority_fee

    signed = w3.eth.account.sign_transaction(tx_data, private_key=acct.key)
    tx_hash = w3.eth.send_raw_transaction(signed.raw_transaction)
    receipt = w3.eth.wait_for_transaction_receipt(tx_hash, timeout=120)

    status = "✅" if receipt["status"] == 1 else "❌ FAILED"
    log("TRANSFER", f"{status} OWB → {funder_address}")
    log("TRANSFER", f"Amount: {human_balance} OWB | TX: {tx_hash.hex()}")

    return tx_hash.hex()


# ============================================================
# MAIN FLOW (CHAINED)
# ============================================================
def do_claim(w3: Web3, session: requests.Session, acct, pk: str, address: str, funder_address: str, index: int) -> dict:
    """
    Execute claim + transfer OWB on the given wallet.
    Uses a FRESH session per wallet to avoid Privy session/cookie reuse.
    Returns dict of tx hashes: {claim, transfer_owb}
    """
    # Fresh session per wallet — critical! Privy reuses user if cookies carry over
    session = get_session()

    print()
    print(f"  {'─' * 56}")
    print(f"  🔄 Claim #{index} | Wallet: {address}")
    print(f"  {'─' * 56}")

    # Check ETH balance
    balance = w3.eth.get_balance(address)
    log("INFO", f"ETH balance: {w3.from_wei(balance, 'ether'):.8f} ETH")

    # SIWE Init
    init_data = siwe_init(session, address)
    nonce = init_data["nonce"]

    # Sign SIWE message
    message, signature = sign_siwe(pk, address, nonce)

    # Authenticate
    auth_data = siwe_authenticate(session, message, signature)
    token = auth_data["token"]
    identity_token = auth_data.get("identity_token", "")

    # Register user (required before claiming)
    register_user(session, token, identity_token)

    # Join agentic (required before claiming)
    join_agentic(session, token)

    # Get claim signature (with retry)
    claim_data = get_claim_signature(session, address, token)
    claim_contract = claim_data["contractAddress"]
    claim_ts = claim_data["ts"]
    claim_sig = claim_data["signature"]

    # Send claim transaction
    claim_tx = send_claim_tx(w3, acct, address, claim_contract, claim_ts, claim_sig)

    # Small delay for token to appear
    time.sleep(2)

    # Transfer OWB → funder
    transfer_tx = transfer_owb_to_funder(w3, acct, address, funder_address)

    print(f"  ✅ Claim #{index} complete!")
    return {"claim": claim_tx, "transfer_owb": transfer_tx}


def main():
    # Validate
    if not FUNDER_PRIVATE_KEY:
        print("❌ Error: Set FUNDER_PRIVATE_KEY environment variable")
        print("   export FUNDER_PRIVATE_KEY='0x...'")
        sys.exit(1)

    pk = FUNDER_PRIVATE_KEY if FUNDER_PRIVATE_KEY.startswith("0x") else f"0x{FUNDER_PRIVATE_KEY}"

    # Funder account
    funder_acct = Account.from_key(pk)
    funder_address = funder_acct.address

    # Connect
    w3 = get_web3()
    session = get_session()

    if not w3.is_connected():
        print("❌ Cannot connect to RPC")
        sys.exit(1)

    funder_balance = w3.from_wei(w3.eth.get_balance(funder_address), "ether")

    count = int(os.environ.get("CLAIM_COUNT", "1"))
    delay = int(os.environ.get("DELAY_SECONDS", "5"))

    print()
    print("  ╔════════════════════════════════════════════════════════╗")
    print("  ║     Clash of Coins - OWB Auto Claimer (Base)          ║")
    print("  ╠════════════════════════════════════════════════════════╣")
    print(f"  ║  Funder:  {funder_address}  ║")
    print(f"  ║  Balance: {str(funder_balance)[:10].ljust(10)} ETH                          ║")
    print(f"  ║  Claims:  {str(count).ljust(10)}                                    ║")
    print(f"  ║  Chain:   Base (8453)                                 ║")
    print(f"  ║  hi")
    print("  ╚════════════════════════════════════════════════════════╝")
    print()

    if funder_balance < FUND_AMOUNT_ETH:
        print(f"  ❌ Funder balance too low ({funder_balance:.8f} ETH)")
        print(f"     Need at least {FUND_AMOUNT_ETH} ETH")
        sys.exit(1)

    log("INFO", f"Chain mode: Funder → W1 → W2 → ... → W{count} → Funder")
    log("INFO", f"OWB tokens always go back to funder after each claim")
    print()

    # ── Pre-generate ALL wallets and save to JSON ──
    wallets_info = []  # list of (acct, pk, address)
    for i in range(count):
        acct_new, pk_new, addr_new = generate_new_wallet()
        wallet_record = {
            "address": addr_new,
            "private_key": pk_new,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "funder": funder_address,
            "claim_index": i + 1,
            "status": "created",
            "txs": {},
        }
        save_wallet(wallet_record)
        wallets_info.append((acct_new, pk_new, addr_new))

    print()
    log("INFO", f"All {count} wallets generated and saved to {WALLETS_FILE}")

    # ── Step 1: Funder sends ETH to Wallet 1 ──
    first_acct, first_pk, first_addr = wallets_info[0]
    log("FUND", f"Funder → Wallet 1 ({first_addr}): {FUND_AMOUNT_ETH} ETH")
    fund_tx = send_eth(
        w3, funder_acct, funder_address, first_addr,
        w3.to_wei(FUND_AMOUNT_ETH, "ether"),
    )
    log("FUND", f"✅ TX: {fund_tx}")

    # ── Chain loop ──
    for i in range(count):
        curr_acct, curr_pk, curr_addr = wallets_info[i]
        is_last = (i == count - 1)

        try:
            # Claim + transfer OWB
            txs = do_claim(w3, session, curr_acct, curr_pk, curr_addr, funder_address, i + 1)

            # Sweep ETH to next wallet or back to funder
            if is_last:
                # Last wallet → sweep back to funder
                log("SWEEP", f"Wallet {i+1} → Funder (last wallet)")
                sweep_tx = sweep_all_eth(w3, curr_acct, curr_addr, funder_address)
            else:
                # Sweep to next wallet
                next_acct, next_pk, next_addr = wallets_info[i + 1]
                log("SWEEP", f"Wallet {i+1} → Wallet {i+2} ({next_addr})")
                sweep_tx = sweep_all_eth(w3, curr_acct, curr_addr, next_addr)

            # Update wallet record
            txs["fund"] = fund_tx if i == 0 else f"from_wallet_{i}"
            txs["sweep_eth"] = sweep_tx
            update_wallet_status(curr_addr, "completed", txs)

        except Exception as e:
            log("ERROR", f"Claim #{i+1} failed: {e}")
            import traceback
            traceback.print_exc()
            update_wallet_status(curr_addr, f"failed: {str(e)[:50]}", {})

            # Try to rescue remaining ETH back to funder
            log("RESCUE", "Attempting to sweep remaining ETH back to funder...")
            try:
                sweep_all_eth(w3, curr_acct, curr_addr, funder_address)
            except Exception as rescue_err:
                log("RESCUE", f"Failed: {rescue_err}")
            break  # Stop chain on error

        if not is_last and delay > 0:
            log("INFO", f"Waiting {delay}s before next claim...")
            time.sleep(delay)

    # ── Final summary ──
    final_balance = w3.from_wei(w3.eth.get_balance(funder_address), "ether")
    print()
    print("  ╔════════════════════════════════════════════════════════╗")
    print("  ║  ALL DONE!                                            ║")
    print(f"  ║  Funder balance: {str(final_balance)[:10].ljust(10)} ETH                    ║")
    print(f"  ║  Total claims:   {count}                                     ║")
    print(f"  ║  Wallets saved:  {WALLETS_FILE:40s}║")
    print("  ╚════════════════════════════════════════════════════════╝")


if __name__ == "__main__":
    main()

