# -*- coding: utf-8 -*-
"""
res.partner extensions for Dutchie customer tracking.

Adds loyalty-id join key, provenance, and stub/review flags used by the
lane-watcher create-on-detect flow and the nightly merge cron.

Note: `x_dutchie_customer_id` (the primary strong-key) + its UNIQUE
constraint live on `mint_dutchie_sync` (this module depends on it —
see mint_pos_bridge/__manifest__.py). We do NOT redeclare the column
here to avoid a duplicate constraint on module upgrade.
"""
import hashlib
import hmac
import secrets

from odoo import api, fields, models


PARTNER_ORIGINS = [
    ('odoo_manual', 'Odoo (manual)'),
    ('web_checkout', 'Web Checkout'),
    ('dutchie_weborder', 'Dutchie (Web Order)'),
    ('dutchie_walkin', 'Dutchie (Walk-in)'),
]


class ResPartner(models.Model):
    _inherit = 'res.partner'

    # Loyalty ID — secondary strong key when no customer_id is captured
    # (mint_dutchie_sync owns x_dutchie_customer_id).
    x_dutchie_loyalty_id = fields.Char(
        string='Dutchie Loyalty ID',
        index=True,
        copy=False,
    )

    # Driver's-license fingerprint — a salted one-way HMAC of the scanned /
    # Dutchie license number (+ issuing state), NEVER the number or image
    # itself. Honors PII-minimization decision #3 (Odoo #101243): we do not
    # reintroduce the raw x_drivers_license fields removed in 0bd7454. The
    # fingerprint is still the strongest real-human dedupe signal — two
    # records for the same person hash identically, so signup can LINK/FLAG
    # duplicates for review. Computed via _dl_hash(); matched via
    # _find_dl_hash_matches(). Restricted to system users (PII-derived).
    x_dl_hash = fields.Char(
        string='DL Fingerprint',
        index=True,
        copy=False,
        groups='base.group_system',
    )

    # Provenance — which system created this partner record.
    x_partner_origin = fields.Selection(
        PARTNER_ORIGINS,
        string='Origin',
        default='odoo_manual',
        index=True,
    )

    # Stub = partner created with minimal info (typically anonymous walk-in
    # observed by the lane watcher before any identifying data arrives).
    # Cleared automatically once the partner has both a real name and at
    # least one of (phone, email, dutchie_customer_id).
    x_is_stub = fields.Boolean(
        string='Is Stub',
        default=False,
        index=True,
    )

    # Flagged by the nightly merge cron when a stub has ambiguous match
    # candidates (2+ strong-key matches, or only weak-key matches). These
    # require human review via POS Bridge → Customers → Needs Merge Review.
    x_merge_needs_review = fields.Boolean(
        string='Needs Merge Review',
        default=False,
        index=True,
    )

    # Audit trail.
    x_first_seen_at = fields.Datetime(string='First Seen')
    x_last_merged_at = fields.Datetime(string='Last Merged')

    def _recompute_stub_flag(self):
        """Clear x_is_stub when the partner has enough identifying data."""
        for partner in self:
            if not partner.x_is_stub:
                continue
            has_identity = bool(
                partner.x_dutchie_customer_id
                or partner.x_dutchie_loyalty_id
                or partner.x_dl_hash
                or partner.phone
                or partner.email
            )
            has_name = bool(partner.name and not partner.name.startswith('Walk-in #'))
            if has_identity and has_name:
                partner.x_is_stub = False

    # ── Driver's-license fingerprint (PII-minimized identity matching) ──────

    @staticmethod
    def _normalize_dl(dl):
        """Uppercase + keep only alphanumerics so a scan and a Dutchie
        identifications value compare equal regardless of spacing/dashes."""
        if not dl:
            return ''
        return ''.join(ch for ch in str(dl).upper() if ch.isalnum())

    @api.model
    def _dl_hash_secret(self):
        """Stable server-side secret for the DL HMAC. Auto-provisioned once
        into ir.config_parameter (system-only). DL numbers are low-entropy,
        so the secret is what stops the fingerprints being brute-forceable —
        keep it secret; rotating it just forces a re-backfill."""
        icp = self.env['ir.config_parameter'].sudo()
        secret = icp.get_param('mint_pos_bridge.dl_hash_secret')
        if not secret:
            secret = secrets.token_hex(32)
            icp.set_param('mint_pos_bridge.dl_hash_secret', secret)
        return secret

    @api.model
    def _dl_hash(self, dl, state=None):
        """HMAC-SHA256 hex of the normalized license number, or '' when
        there's nothing to hash. Never stores or returns the raw number —
        callers pass the DL transiently and keep only this fingerprint.

        The fingerprint is DL-number-only (issuing state is intentionally NOT
        mixed in): the web signup does not forward the scanned state, so
        folding state in here would make signup and the Dutchie backfill hash
        differently and never collide. `state` is accepted for call-site
        compatibility but ignored. Rare cross-jurisdiction DL collisions are
        caught by the "flag for merge review" step (a human confirms)."""
        norm = self._normalize_dl(dl)
        if not norm:
            return ''
        secret = self._dl_hash_secret().encode('utf-8')
        return hmac.new(secret, norm.encode('utf-8'), hashlib.sha256).hexdigest()

    def _find_dl_hash_matches(self, dl, state=None):
        """OTHER partners whose DL fingerprint equals this license's,
        excluding records in `self`. Non-destructive: used to LINK/FLAG
        duplicate identities (e.g. set x_merge_needs_review at signup) so a
        human/merge step consolidates later. Never merges or reassigns."""
        h = self._dl_hash(dl, state)
        if not h:
            return self.browse()
        domain = [('x_dl_hash', '=', h)]
        if self.ids:
            domain.append(('id', 'not in', self.ids))
        return self.sudo().search(domain)

    @api.model
    def _apply_dl_fingerprints(self, rows):
        """Backfill x_dl_hash from an external DL source (e.g. Dutchie
        identifications[].DriversLicenseId, fed in by a mintinvsvc/script
        driver). Odoo never reads Dutchie itself — the caller passes the DL
        transiently and we keep only the fingerprint.

        `rows`: iterable of dicts, each with a raw 'drivers_license' plus one
        of 'partner_id' or 'customer_id' (matched to x_dutchie_customer_id),
        and optional 'state'.

        Idempotent + non-destructive: computes the same HMAC used at signup,
        writes it only where absent, and flags any resulting fingerprint
        collision (e.g. a web signup + this synced profile) for merge review.
        Raw DL is discarded after hashing. Returns per-outcome counts.
        """
        Partner = self.env['res.partner'].sudo()
        updated = skipped = unmatched = flagged = 0
        for row in rows or []:
            dl = (row or {}).get('drivers_license')
            if not dl:
                skipped += 1
                continue
            partner = self.browse()
            if row.get('partner_id'):
                partner = Partner.browse(int(row['partner_id'])).exists()
            elif row.get('customer_id'):
                partner = Partner.search(
                    [('x_dutchie_customer_id', '=', str(row['customer_id']))], limit=1)
            if not partner:
                unmatched += 1
                continue
            if partner.x_dl_hash:
                skipped += 1
                continue
            h = self._dl_hash(dl, row.get('state'))
            if not h:
                skipped += 1
                continue
            partner.write({'x_dl_hash': h})
            updated += 1
            dupes = Partner.search([('x_dl_hash', '=', h), ('id', '!=', partner.id)])
            if dupes:
                (partner | dupes).write({'x_merge_needs_review': True})
                flagged += 1
        return {'updated': updated, 'skipped': skipped,
                'unmatched': unmatched, 'flagged': flagged}
