"""Demo accounts, roles, authorization and local credential provisioning."""
import hashlib
import hmac
import secrets

ADMIN = "admin"
MANAGER_OF = {"applicant1": "manager1", "applicant2": "manager2"}
APPLICANTS = frozenset(MANAGER_OF)
MANAGERS = frozenset(MANAGER_OF.values())
# The administrator approves any request and watches activity but does not submit requests.
APPROVERS = MANAGERS | {ADMIN}
CATALOG_EDITORS = MANAGERS | {ADMIN}

ACCOUNT_LABELS = {
    "applicant1": "Žadatel 1", "manager1": "Manažer 1",
    "applicant2": "Žadatel 2", "manager2": "Manažer 2", ADMIN: "Administrátor",
}


def require(account, allowed):
    if account not in allowed:
        raise PermissionError("K této akci nemáte oprávnění.")


def manager_for(applicant):
    """The manager who decides this applicant's requests."""
    require(applicant, APPLICANTS)
    return MANAGER_OF[applicant]


def digest(secret):
    # Passwords and session tokens are random (192 and 256 bits), so a plain hash is enough.
    return hashlib.sha256(secret.encode()).hexdigest()


def authenticate(account, password, hashes):
    expected = hashes.get(account, "")
    return account in ACCOUNT_LABELS and bool(expected) and hmac.compare_digest(digest(password), expected)


if __name__ == "__main__":
    passwords = {account: secrets.token_urlsafe(24) for account in ACCOUNT_LABELS}
    print("Private credentials (store in a password manager):")
    for account, password in passwords.items():
        print(f"{account}: {password}")
    print("\nAppend the following block to Streamlit Secrets:\n\n[login_hashes]")
    for account, password in passwords.items():
        print(f'{account} = "{digest(password)}"')
