"""Print the DNS records your domain needs, ready to paste into your registrar.

    make web-dns

Covers email (SES DKIM signing, the bounce domain, DMARC) for MAIL_DOMAIN and, for
SITE_DOMAIN, the HTTPS certificate's validation records and the website itself. Records
pointing at AWS must be "DNS only" (Cloudflare: grey cloud), not proxied.
"""

from __future__ import annotations

import sys

import boto3

STACK = "canvas-reminder-web"
REGION = "ap-southeast-2"


def mail_records(domain: str) -> list[tuple[str, str, str]]:
    identity = boto3.client("sesv2", region_name=REGION).get_email_identity(EmailIdentity=domain)
    print(f"Email ({domain}): DKIM {identity['DkimAttributes']['Status']}")
    records = [
        ("CNAME", f"{token}._domainkey.{domain}", f"{token}.dkim.amazonses.com")
        for token in identity["DkimAttributes"].get("Tokens", [])
    ]
    return [
        *records,
        ("MX", f"mail.{domain}", f"10 feedback-smtp.{REGION}.amazonses.com"),
        ("TXT", f"mail.{domain}", "v=spf1 include:amazonses.com ~all"),
        ("TXT", f"_dmarc.{domain}", "v=DMARC1; p=none;"),
    ]


def site_records(domain: str) -> list[tuple[str, str, str]]:
    acm = boto3.client("acm", region_name="us-east-1")
    certs = acm.list_certificates(Includes={"keyTypes": ["RSA_2048", "EC_prime256v1"]})[
        "CertificateSummaryList"
    ]
    arn = next((c["CertificateArn"] for c in certs if c["DomainName"] == domain), None)
    if arn is None:
        print(f"No certificate for {domain} in us-east-1 yet. Request one with:")
        print(
            f"  aws acm request-certificate --region us-east-1 --domain-name {domain}"
            f" --subject-alternative-names www.{domain} --validation-method DNS"
        )
        return []
    cert = acm.describe_certificate(CertificateArn=arn)["Certificate"]
    print(f"Website certificate ({domain}): {cert['Status']}\n  SITE_CERT_ARN={arn}")
    records = []
    for option in cert["DomainValidationOptions"]:
        record = option.get("ResourceRecord")
        if not record:
            continue
        entry = (record["Type"], record["Name"].rstrip("."), record["Value"].rstrip("."))
        if entry not in records:  # the domain and www share one record
            records.append(entry)
    stack = boto3.client("cloudformation", region_name=REGION).describe_stacks(StackName=STACK)
    outputs = {o["OutputKey"]: o["OutputValue"] for o in stack["Stacks"][0]["Outputs"]}
    target = outputs.get("DistributionDomain")
    if target:
        records += [("CNAME", domain, target), ("CNAME", f"www.{domain}", target)]
    return records


def main(mail_domain: str = "", site_domain: str = "") -> None:
    records = (mail_records(mail_domain) if mail_domain else []) + (
        site_records(site_domain) if site_domain else []
    )
    print()
    for kind, name, value in records:
        print(f"{kind:<6} {name}\n       {value}")


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
