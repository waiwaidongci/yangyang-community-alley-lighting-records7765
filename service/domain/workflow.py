"""Wire each guide's actions through the same transactional operator interface."""
from . import audiences, decisions, desk, handover, index, releases


def configure(db):
    releases.configure(db)
    audiences.configure(db)
    index.configure(db)
    desk.configure(db)
    handover.configure(db)


def stage(db, data):
    return releases.stage(db, data, decisions.validate, index.write)


ACTIONS = {
    "open-evidence-shelf": releases.create,
    "advance-evidence-clock": releases.advance,
    "edition-change-summary": releases.edition_changes,
    "stage-alley-notice-edition": stage,
    "publish-alley-notice-edition": releases.publish,
    "register-audience": audiences.grant,
    "revoke-audience": audiences.revoke,
    "show-audience": audiences.inspect,
    "check-audience-export": audiences.check_export,
    "review-audience-transfer": audiences.review_transfer,
    "reader-epoch-history": audiences.replay_summary,
    "compare-audience-epoch": audiences.profile_change,
    "explain-alley-notice": index.answer,
    "verify-reference": index.verify,
    "recheck-proof-set": index.compare_proof_set,
    "diagnose-alley-lamp-scope": index.reconcile,
    "compare-evidence-questions": index.compare,
    "explain-retrieved-excerpts": index.explain,
    "open-alley-notice-question": desk.open_file,
    "refine-evidence-question": desk.follow,
    "read-current-evidence": desk.reread,
    "list-evidence-turns": desk.recent_turns,
    "record-evidence-diagnostic": desk.record_diagnostic,
    "diagnostic-run-history": desk.diagnostic_timeline,
    "prepare-evidence-copy": desk.prepare,
    "issue-evidence-copy": desk.issue,
    "withdraw-evidence-copy": desk.withdraw,
    "record-shift-check": handover.record_check,
    "record-shift-correction": handover.record_correction,
    "shift-check-history": handover.shift_history,
    "show-check-ledger": handover.check_ledger,
    "cut-handover-scroll": handover.cut_handover_scroll,
    "activate-handover-scroll": handover.activate_handover_scroll,
    "show-handover-scroll": handover.show_handover_scroll,
    "read-handover-cell": handover.read_handover_cell,
    "submit-lamp-request": handover.submit_lamp_request,
    "receive-original-sheet": handover.receive_original_sheet,
    "inspect-lamp-request": handover.inspect_lamp_request,
    "show-empty-runs": handover.empty_run_ledger,
}

REPLAY_ACTIONS = set()
