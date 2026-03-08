"""Gmail Cleaner - Fetch, classify, and label Gmail messages."""

import argparse
import email.utils
import json
import os
import sys
import time

from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

SCOPES = ["https://www.googleapis.com/auth/gmail.modify"]


# ---------- Task 3: Auth ----------


def get_gmail_service():
    """Authenticate and return a Gmail API service instance."""
    creds = None
    token_changed = False
    try:
        creds = Credentials.from_authorized_user_file("token.json", SCOPES)
    except FileNotFoundError:
        pass

    if creds and creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
        except RefreshError:
            print(
                "Error: Authentication expired. Deleting token.json"
                " — please re-run to re-authenticate."
            )
            os.remove("token.json")
            sys.exit(1)
        token_changed = True
    elif not creds or not creds.valid:
        flow = InstalledAppFlow.from_client_secrets_file("credentials.json", SCOPES)
        creds = flow.run_local_server(port=0)
        token_changed = True

    if token_changed:
        with open("token.json", "w") as f:
            f.write(creds.to_json())

    return build("gmail", "v1", credentials=creds)


# ---------- Task 4: Email Fetching ----------


def fetch_all_messages(service):
    """Fetch all message IDs from the user's mailbox using pagination."""
    msg_ids = []
    page_token = None

    while True:
        kwargs = {"userId": "me", "maxResults": 500}
        if page_token:
            kwargs["pageToken"] = page_token

        response = service.users().messages().list(**kwargs).execute()
        messages = response.get("messages", [])
        msg_ids.extend(m["id"] for m in messages)
        print(f"Fetched {len(msg_ids)} message IDs...")

        page_token = response.get("nextPageToken")
        if not page_token:
            break

    return msg_ids


def fetch_message_metadata(service, msg_ids):
    """Fetch metadata for messages in batches of 100 with exponential backoff."""
    results = []
    failed_ids = []

    def _make_callback(batch_results):
        def callback(request_id, response, exception):
            if exception is not None:
                print(f"  Error fetching {request_id}: {exception}")
                failed_ids.append(request_id)
                return
            headers = {
                h["name"]: h["value"]
                for h in response.get("payload", {}).get("headers", [])
            }
            batch_results.append(
                {
                    "id": response["id"],
                    "from": headers.get("From", ""),
                    "subject": headers.get("Subject", ""),
                    "has_unsubscribe": "List-Unsubscribe" in headers,
                }
            )

        return callback

    for i in range(0, len(msg_ids), 100):
        batch_chunk = msg_ids[i : i + 100]
        retries = 0
        max_retries = 5

        while retries <= max_retries:
            try:
                batch_results = []
                batch = service.new_batch_http_request(
                    callback=_make_callback(batch_results)
                )
                for msg_id in batch_chunk:
                    batch.add(
                        service.users()
                        .messages()
                        .get(
                            userId="me",
                            id=msg_id,
                            format="metadata",
                            metadataHeaders=["From", "Subject", "List-Unsubscribe"],
                        ),
                        request_id=msg_id,
                    )
                batch.execute()
                results.extend(batch_results)
                print(
                    f"Fetching metadata... {min(i + 100, len(msg_ids))}/{len(msg_ids)}",
                    end="\r",
                    flush=True,
                )
                break
            except HttpError as e:
                if e.resp.status == 429 and retries < max_retries:
                    wait = 2**retries
                    print(f"  Rate limited, retrying in {wait}s...")
                    time.sleep(wait)
                    retries += 1
                else:
                    raise

    print()  # newline after \r progress

    if failed_ids:
        print(
            f"Warning: {len(failed_ids)} message(s) failed to fetch and were skipped."
        )

    return results


# ---------- Task 5: Classification ----------


def load_categories(path="categories.json"):
    """Load category definitions from a JSON file."""
    with open(path) as f:
        data = json.load(f)
    return data["categories"]


def extract_domain(from_header):
    """Extract lowercase domain from a From header like 'Name <email@domain.com>'."""
    _, addr = email.utils.parseaddr(from_header)
    if "@" in addr:
        return addr.split("@", 1)[1].lower()
    return ""


def classify_message(msg, categories):
    """Classify a single message against category rules. First match wins."""
    _, addr = email.utils.parseaddr(msg["from"])
    domain = ""
    from_local = ""
    if "@" in addr:
        local, dom = addr.split("@", 1)
        domain = dom.lower()
        from_local = local.lower() + "@"

    subject_lower = msg["subject"].lower()

    for cat in categories:
        if cat.get("is_catch_all", False):
            continue

        # Check domain match (endswith for subdomain support)
        if domain and any(
            domain == d or domain.endswith("." + d) for d in cat.get("domains", [])
        ):
            return cat["label"]

        # Check sender patterns (e.g. "newsletter@")
        if from_local and any(
            from_local == p.lower() for p in cat.get("sender_patterns", [])
        ):
            return cat["label"]

        # Check subject keywords
        if any(kw.lower() in subject_lower for kw in cat.get("subject_keywords", [])):
            return cat["label"]

        # Note: check_unsubscribe_header is intentionally NOT a standalone
        # signal. Many transactional emails include List-Unsubscribe headers.
        # The has_unsubscribe field is available for future use as a
        # supporting/tie-breaking signal alongside other matches.

    return "Other"


def classify_all(messages, categories):
    """Classify all messages and return {label: [msg_ids]}."""
    classified = {}
    for i, msg in enumerate(messages, 1):
        label = classify_message(msg, categories)
        classified.setdefault(label, []).append(msg["id"])
        if i % 1000 == 0:
            print(f"Classified {i}/{len(messages)} messages...")

    return classified


# ---------- Task 7: Label Creation & Tagging ----------


def get_or_create_labels(service, label_names):
    """Ensure Gmail labels exist, creating any that are missing. Return {name: id}."""
    response = service.users().labels().list(userId="me").execute()
    existing = {lbl["name"]: lbl["id"] for lbl in response.get("labels", [])}

    label_map = {}
    for name in label_names:
        if name in existing:
            label_map[name] = existing[name]
            print(f"Label '{name}' already exists.")
        else:
            body = {
                "name": name,
                "labelListVisibility": "labelShow",
                "messageListVisibility": "show",
            }
            created = (
                service.users().labels().create(userId="me", body=body).execute()
            )
            label_map[name] = created["id"]
            print(f"Created label '{name}'.")

    return label_map


def apply_labels(service, classified, label_map):
    """Batch-apply Gmail labels to classified messages with exponential backoff."""
    for category, msg_ids in classified.items():
        if category == "Other":
            continue

        label_id = label_map.get(category)
        if not label_id:
            print(f"Skipping '{category}': no label ID found.")
            continue

        for i in range(0, len(msg_ids), 1000):
            batch = msg_ids[i : i + 1000]
            retries = 0
            max_retries = 5

            while retries <= max_retries:
                try:
                    service.users().messages().batchModify(
                        userId="me",
                        body={"ids": batch, "addLabelIds": [label_id]},
                    ).execute()
                    break
                except HttpError as e:
                    if e.resp.status == 429 and retries < max_retries:
                        wait = 2**retries
                        print(f"  Rate limited, retrying in {wait}s...")
                        time.sleep(wait)
                        retries += 1
                    else:
                        raise

        print(f"Applied '{category}' to {len(msg_ids)} emails")


# ---------- Task 6: Dry-Run Output & CLI ----------


def print_summary(classified, messages):
    """Print a summary of classified emails with top sender domains."""
    msg_lookup = {m["id"]: m for m in messages}

    print("\n" + "=" * 60)
    print("CLASSIFICATION SUMMARY")
    print("=" * 60)

    total = 0
    for label in sorted(classified.keys()):
        ids = classified[label]
        total += len(ids)

        # Collect unique sender domains
        domains = {}
        for msg_id in ids:
            msg = msg_lookup.get(msg_id)
            if msg:
                d = extract_domain(msg["from"])
                if d:
                    domains[d] = domains.get(d, 0) + 1

        top_domains = sorted(domains.items(), key=lambda x: -x[1])[:5]
        domain_str = ", ".join(f"{d} ({c})" for d, c in top_domains)

        print(f"\n{label}: {len(ids)} emails")
        if top_domains:
            print(f"  Top senders: {domain_str}")

    print(f"\nTotal emails processed: {total}")
    print('Run with --apply to create labels and tag emails.')


def main():
    parser = argparse.ArgumentParser(description="Gmail Cleaner")
    parser.add_argument(
        "--apply",
        action="store_true",
        default=False,
        help="Apply labels to emails (default: dry-run only)",
    )
    args = parser.parse_args()

    try:
        service = get_gmail_service()
    except FileNotFoundError:
        print(
            "Error: credentials.json not found.\n"
            "Download it from Google Cloud Console "
            "(APIs & Services > Credentials > OAuth 2.0 Client IDs).\n"
            "Save it as 'credentials.json' in this directory."
        )
        sys.exit(1)

    try:
        msg_ids = fetch_all_messages(service)
        if not msg_ids:
            print("No messages found.")
            return

        messages = fetch_message_metadata(service, msg_ids)
    except HttpError as e:
        print(f"Error communicating with Gmail API: {e}")
        sys.exit(1)

    try:
        categories = load_categories()
    except FileNotFoundError:
        print(
            "Error: categories.json not found.\n"
            "This file defines the email classification rules."
        )
        sys.exit(1)
    except (json.JSONDecodeError, KeyError) as e:
        print(f"Error: categories.json is malformed: {e}")
        sys.exit(1)

    classified = classify_all(messages, categories)

    print_summary(classified, messages)

    if args.apply:
        try:
            label_names = [lbl for lbl in classified if lbl != "Other"]
            label_map = get_or_create_labels(service, label_names)
            apply_labels(service, classified, label_map)
        except HttpError as e:
            print(f"Error applying labels: {e}")
            sys.exit(1)


if __name__ == "__main__":
    main()
