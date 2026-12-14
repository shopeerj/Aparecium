---
name: meeting-notes
description: Assemble and review meeting notes grounded in permitted transcript segments from one meeting.
---

# Meeting notes

The meeting workflow passes one finalized, redacted transcript with stable segment IDs. Produce a topic and structured items. Each item cites the segment and quotes the source text in its evidence fields. Distinguish decisions, proposals, targets, open questions, action items and background. Preserve conditions, scope, numbers and any comparison basis. Add roles, deadlines, dependencies and action status only when supported. Mark unclear or conflicting information as pending verification.

The generation stage produces a candidate. A separate review checks it against the same transcript for omissions, unsupported assertions and unclear evidence. One revision receives the review feedback. A candidate with unresolved review issues is clearly labeled 待复核 on delivery.

The SeaTalk view follows Shop Agent's four sections: 会议背景, 关键结论, 待确认问题, 行动项. Mark proposals and targets within 关键结论. Include the verified end time in Shanghai time, recognized speakers and a short source note. Keep all four sections, using an explicit empty state when appropriate. Render topic and business wording in the private chat. Evidence IDs, workflow IDs and review diagnostics live in the local record.

The signed-in owner's live trial automatically delivers notes after a verified host end and finalized transcript. The skill supplies the meeting section of the private-chat guide through `guide_section`. The resident guide explains per-meeting dispatch approval and keeps historic note commands available between approved meetings.

The local fixture adapter consumes labeled synthetic transcript segments. The live trial adapter uses the signed-in company Codex CLI with `gpt-6.2-sol`. Both use the same structured contract, evidence validation, review feedback and delivery. Provider failures preserve the transcript and block automatic delivery until the operation can be reconciled.
