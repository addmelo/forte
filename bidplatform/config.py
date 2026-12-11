# Copyright (c) 2026 Alex Melo. Licensed only for Forte Builders LLC's internal use; see LICENSE.
"""Settings, read from environment variables or a .env file (see .env.example)."""
from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # Database: SQLite for local use, Postgres (e.g. Supabase) in the cloud.
    database_url: str = "sqlite:///./bidplatform.db"

    # File storage: "local" keeps files in storage_dir; "s3" uses any S3-compatible
    # bucket (Supabase Storage, AWS S3, Cloudflare R2).
    storage_backend: str = "local"
    storage_dir: str = "./storage"
    # How often (seconds) to check the Projects folder for files added on this PC. 0 = off.
    folder_scan_seconds: int = 60
    # How often (seconds) to check each team member's mailbox for new mail (Email section). 0 = off.
    mail_sync_seconds: int = 300
    # Mail host (MAIL_SERVER in .env): filled in for each new mailbox, can be changed on the settings page
    mail_server: str = ""
    mail_imap_port: int = 993
    mail_smtp_port: int = 587
    mail_smtp_security: str = "starttls"
    # Refresh: reads the mailboxes every day at refresh_time (local) and on "Refresh bids".
    refresh_time: str = "06:30"
    pdf_browser: str = "chrome"   # browser used to print proposal PDFs: chrome, msedge (falls back to the other)
    snapshot_path: str = str(Path(__file__).resolve().parents[1] / "data" / "raw_invites.psv")
    # Database backups: daily copy in backup_dir; also copied to backup_offsite_dir if set
    # (usually set on the Backups page instead, e.g. a Google Drive folder).
    backup_dir: str = "./backups"
    backup_offsite_dir: str = ""
    backup_daily: bool = True
    # Today page: a project sitting in Takeoff, Pricing or Reviewing this many days is "stuck";
    # a Submitted bid with no result after follow_up_days needs a follow-up with the GC.
    stuck_days: int = 5
    follow_up_days: int = 14
    s3_bucket: str = ""
    s3_endpoint_url: str = ""
    s3_region: str = "us-east-1"
    s3_access_key_id: str = ""
    s3_secret_access_key: str = ""

    # Web app login (HTTP basic auth). Leave password empty only for local use.
    app_username: str = "forte"
    app_password: str = ""
    timezone: str = "America/Denver"
    public_base_url: str = "http://localhost:8000"

    # BuildingConnected API (Autodesk Platform Services, 3-legged OAuth).
    aps_client_id: str = ""
    aps_client_secret: str = ""
    aps_scopes: str = "data:read"
    aps_auth_base: str = "https://developer.api.autodesk.com/authentication/v2"
    bc_api_base: str = "https://developer.api.autodesk.com/construction/buildingconnected/v2"

    # Trades Forte bids (lowercase keywords matched against an invite's trade package).
    envelope_trades: str = ("masonry,eifs,stucco,siding,metal panel,wall panel,metal wall,"
                            "skin panel,exterior,stone,waterproofing,thermal and moisture,"
                            "acm,composite,plaster,sheet metal,air barrier,divisions 03, 04")
    interior_trades: str = ("flooring,carpet,vct,tile,tiling,resilient,drywall,gypsum,framing,"
                            "polished concrete,epoxy")
    site_trades: str = "site concrete,unit pavers,curbing"
    # Trade groups Forte is bidding right now. Interior was turned off on 2026-10-22 to focus on exterior
    # work; add ",Interior" here (or BID_GROUPS in .env) to count flooring and other interior packages again.
    bid_groups: str = "Envelope,Site"
    excluded_trades: str = "asphalt,striping,frp,building insulation,divisions 2, 3, 5, 6"
    # Forte doesn't do roofing (2026-10-22). A roofing or roof-drainage package is not Forte's trade unless it
    # also names envelope work (e.g. "Metal Panels/Metal Roofing" still counts).
    roofing_trades: str = "roofing,gutter,downspout"

    # Priority score (scheme v2, 2026-10-21). Weights per sub-score:
    weight_urgency: float = 3
    weight_size: float = 2
    weight_fit: float = 2
    weight_gc: float = 1.5
    tier_a_cutoff: float = 23
    tier_b_cutoff: float = 18
    # Fit: an envelope package counts fit_envelope, an interior or site package fit_other (max 4).
    fit_envelope: float = 1.0
    fit_other: float = 0.5
    # Bids due within rush_days are flagged Rush instead of getting the top urgency score.
    rush_days: float = 2
    # Points when the GC left the building size blank (neutral, not "tiny").
    unknown_size_points: int = 2


@lru_cache
def get_settings() -> Settings:
    return Settings()


def keywords(csv: str) -> list[str]:
    # "divisions 03, 04" contains a comma, so split on commas not followed by a space.
    import re
    return [k.strip() for k in re.split(r",(?! )", csv) if k.strip()]
