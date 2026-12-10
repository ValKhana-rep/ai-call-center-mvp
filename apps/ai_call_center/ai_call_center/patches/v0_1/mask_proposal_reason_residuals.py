"""LEAK-01 residuals: re-scrub ``AI Management Proposal.reason`` rows stored before the masker closed the five
remaining cases (a date followed by more digit groups, a number split across a line break, ``/`` ``,`` ``_``
separators, an e-mail address whose domain has no dot, spelled-out digits).

Frappe never re-runs a listed patch, and ``mask_proposal_reason_contacts`` already ran on every site that had one, so
this is a new patch line that runs the same scrub again. It adds no logic of its own: it calls
``mask_proposal_reason_contacts.execute``, which only re-masks the field the masker already covers (``reason``, with
the action hash and the linked request fingerprint recomputed by the same rules and the same audit row), never
deletes a row, skips a row whose reason no longer changes (so a second run writes nothing) and leaves open
proposals that can still be approved or executed for a later run. The deploy procedure and the ``remaining`` check
are those of ``mask_proposal_reason_contacts`` (zero open proposals before ``bench migrate``).
"""

from ai_call_center.patches.v0_1 import mask_proposal_reason_contacts


def execute() -> None:
	mask_proposal_reason_contacts.execute()
