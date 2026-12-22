"""RosterReading -> Markdown for the editors (data/reports/candidatures.md), in French."""

from observatoire.application.track_roster import RosterReading
from observatoire.domain.models import CandidacyStatus
from observatoire.domain.roster import Confidence, StoredObservation

_STATUS = {
    CandidacyStatus.DECLARED: "déclaré",
    CandidacyStatus.DESIGNATED: "désigné",
    CandidacyStatus.WITHDRAWN: "retiré",
    CandidacyStatus.PROSPECTIVE: "pressenti",
}
_CONFIDENCE = {
    Confidence.PATTERN: "motif repéré (piste)",
    Confidence.PRESS: "presse",
    Confidence.AGGREGATOR: "liste communautaire",
    Confidence.PARTY: "parti",
    Confidence.OWN_WORDS: "propres mots",
    Confidence.EDITORIAL: "rédaction",
    Confidence.OFFICIAL: "officiel",
}


def _line(item: StoredObservation) -> str:
    seen = item.observation
    day = seen.effective_on.isoformat() if seen.effective_on else "date non précisée"
    words = f" — « {seen.evidence} »" if seen.evidence else ""
    return (
        f"{_STATUS[seen.status]} le {day} selon {seen.source_id}"
        f" ({_CONFIDENCE[seen.confidence]}, vu depuis le {item.first_seen_at.date()})"
        f" <{seen.source_url}>{words}"
    )


def render_candidacy_note(reading: RosterReading) -> str:
    lines = ["# Candidatures : à vérifier", ""]
    if reading.failed_sources:
        lines += [f"Sources illisibles ce matin : {', '.join(reading.failed_sources)}.", ""]
    flagged = [s for s in reading.states if s.alert or s.leads]
    if not flagged and not reading.unlisted:
        lines.append("Rien ne contredit config/candidates.yaml.")
    for state in flagged:
        ours = _STATUS[state.published.status] if state.published else "non renseigné"
        lines += ["", f"## {state.candidate_id} — chez nous : {ours}"]
        if state.alert:
            lines.append(f"- **Affiché sur le site, non vérifié** : {_line(state.alert)}")
        lines += [f"- Piste : {_line(lead)}" for lead in state.leads]
        lines.append("- À faire : relire la source, puis mettre à jour config/candidates.yaml.")
    if reading.unlisted:
        lines += ["", "## Déclarés ailleurs, absents de notre liste"]
        lines += [f"- {o.observation.name} : {_line(o)}" for o in reading.unlisted]
    return "\n".join(lines) + "\n"
