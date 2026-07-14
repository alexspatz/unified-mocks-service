from typing import Dict, List, Optional
from collections import deque
import os
import random
from models import ServiceConfig, ServiceMode, SequenceConfig, LogEntry, PendingRequest


class InMemoryStorage:
    def __init__(self):
        self.configs: Dict[str, ServiceConfig] = {
            "payment": ServiceConfig(
                mode=ServiceMode.AUTO_SUCCESS,
                timeout_seconds=30,
                default_response="SUCCESS"
            ),
            "qr_first_provider": ServiceConfig(
                # Mode + delay are env-backed so they survive Railway restarts.
                # QR_MODE: AUTO_SUCCESS | AUTO_FAILURE | MANUAL | SEQUENCE (default AUTO_SUCCESS).
                mode=ServiceMode[os.getenv("QR_MODE", "AUTO_SUCCESS").upper()]
                if os.getenv("QR_MODE", "AUTO_SUCCESS").upper() in ServiceMode.__members__
                else ServiceMode.AUTO_SUCCESS,
                timeout_seconds=30,
                default_response="SUCCESS",
                delay_seconds=int(os.getenv("QR_DELAY_SECONDS", "0")),
            ),
            "fiscal": ServiceConfig(
                mode=ServiceMode.AUTO_SUCCESS,
                timeout_seconds=30,
                default_response="SUCCESS"
            ),
            "kds": ServiceConfig(
                mode=ServiceMode.AUTO_SUCCESS,
                timeout_seconds=30,
                default_response="OK"
            ),
            "printer": ServiceConfig(
                mode=ServiceMode.AUTO_SUCCESS,
                timeout_seconds=30,
                default_response="SUCCESS"
            )
        }

        self.logs: deque = deque(maxlen=1000)
        self.pending_requests: Dict[str, PendingRequest] = {}
        self.manual_responses: Dict[str, str] = {}  # Store manual responses

        # Counters for generating IDs
        self.payment_id_counter = 1809
        self.fiscal_doc_counter = 1
        self.kds_ticket_counter = 1

        # --- QR payment (async YooKassa-style) state ---
        # In-memory only, no DB. Records are dicts keyed by payment/refund UUID and
        # auto-purged after a short TTL (see mocks.py).
        self.qr_payments: Dict[str, dict] = {}
        self.qr_refunds: Dict[str, dict] = {}

        # QR config — all have safe in-code defaults; NO new Railway env vars required.
        # Env vars, if set, only override the defaults.
        self.qr_api_key: str = os.getenv("QR_API_KEY", "test-secret")
        self.qr_require_auth: bool = os.getenv("QR_REQUIRE_AUTH", "true").lower() != "false"
        self.qr_confirmation_timeout: int = int(os.getenv("QR_CONFIRMATION_TIMEOUT", "20"))
        # How long a QR payment/refund record stays in memory (queryable + refundable).
        self.qr_record_ttl: int = int(os.getenv("QR_RECORD_TTL", "300"))  # 5 min default
        # Kiosk callback targets (both ngrok + hetzner); set at runtime via Telegram.
        self.kiosk_callback_urls: List[str] = [
            u.strip() for u in os.getenv("KIOSK_CALLBACK_URLS", "").split(",") if u.strip()
        ]
        # Bot username for the Telegram deep link — derived at runtime from get_me().
        self.bot_username: Optional[str] = None
        # Host for the deep link. t.me is canonical but can be blocked/suspended on some
        # networks; telegram.me / telegram.dog are official aliases that work the same.
        # Change QR_DEEPLINK_HOST when t.me is unreachable (no redeploy of code needed).
        self.deeplink_host: str = os.getenv("QR_DEEPLINK_HOST", "t.me")
        # Log channel/group for the activity + QR-payload feed. If set, the config bot
        # posts there instead of DMing each admin. Falls back to admin DMs if empty.
        self.log_chat_id: Optional[str] = os.getenv("TELEGRAM_LOG_CHAT_ID") or None

    def get_config(self, service: str) -> ServiceConfig:
        return self.configs.get(service)

    def update_config(self, service: str, config: ServiceConfig):
        # Generate sequence if needed
        if config.mode == ServiceMode.SEQUENCE and config.sequence_config:
            sequence = (
                ["SUCCESS"] * config.sequence_config.success_count +
                ["FAILURE"] * config.sequence_config.failure_count
            )
            random.shuffle(sequence)
            config.sequence_config.remaining = sequence

        self.configs[service] = config

    def get_all_configs(self) -> Dict[str, ServiceConfig]:
        return self.configs

    def add_log(self, log: LogEntry):
        self.logs.append(log)

    def get_logs(self, limit: int = 100) -> List[LogEntry]:
        return list(self.logs)[-limit:]

    def add_pending_request(self, request: PendingRequest):
        self.pending_requests[request.request_id] = request

    def get_pending_request(self, request_id: str) -> Optional[PendingRequest]:
        return self.pending_requests.get(request_id)

    def remove_pending_request(self, request_id: str):
        if request_id in self.pending_requests:
            del self.pending_requests[request_id]

    def get_next_payment_id(self) -> int:
        self.payment_id_counter += 1
        return self.payment_id_counter

    def get_next_fiscal_doc_number(self) -> str:
        doc_num = f"FD-TEST-{self.fiscal_doc_counter:04d}"
        self.fiscal_doc_counter += 1
        return doc_num

    def get_next_kds_ticket_id(self) -> str:
        ticket_id = f"KDS-TEST-{self.kds_ticket_counter:04d}"
        self.kds_ticket_counter += 1
        return ticket_id

    def get_next_sequence_response(self, service: str) -> Optional[str]:
        config = self.configs.get(service)
        if not config or not config.sequence_config or not config.sequence_config.remaining:
            return None

        response = config.sequence_config.remaining.pop(0)

        # Regenerate sequence if empty
        if not config.sequence_config.remaining:
            sequence = (
                ["SUCCESS"] * config.sequence_config.success_count +
                ["FAILURE"] * config.sequence_config.failure_count
            )
            random.shuffle(sequence)
            config.sequence_config.remaining = sequence

        return response


# Global storage instance
storage = InMemoryStorage()
