"""Composition root: the only module that instantiates concrete adapters and wires them.

Implemented: collect, import-legacy, segment, corpus, annotate, register, usage.
TODO: score, report and run-all, if the register ever publishes a score.
"""

import argparse
import sys
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

import httpx

from observatoire.adapters.extraction.trafilatura_extractor import TrafilaturaExtractor
from observatoire.adapters.llm.fake_llm_client import FakeLLMClient
from observatoire.adapters.llm.llm_annotator import LLMAnnotator
from observatoire.adapters.llm.llm_framer import LLMFramer
from observatoire.adapters.llm.llm_scorer import LLMScorer
from observatoire.adapters.llm.llm_speech_check import LLMSpeechCheck
from observatoire.adapters.llm.llm_voice_namer import LLMVoiceNamer
from observatoire.adapters.llm.mistral_client import MistralClient
from observatoire.adapters.llm.prompt_template import PromptTemplate
from observatoire.adapters.llm.recorded_llm_client import (
    BatchRequestWriter,
    RecordedLLMClient,
    load_answers,
)
from observatoire.adapters.llm.voxtral_diarizer import VoxtralDiarizer
from observatoire.adapters.reporting.candidacy_note import render_candidacy_note
from observatoire.adapters.reporting.corpus_html_renderer import CorpusHtmlRenderer
from observatoire.adapters.reporting.register_data_script import RegisterDataScript
from observatoire.adapters.reporting.static_site import write_site
from observatoire.adapters.reporting.watch_markdown import WatchMarkdown
from observatoire.adapters.sources.apify_client import ApifyClient
from observatoire.adapters.sources.assemblee_nationale_reader import AssembleeNationaleReader
from observatoire.adapters.sources.html_page_reader import HtmlPageReader
from observatoire.adapters.sources.http_client import PoliteHttpClient, robots_fetcher
from observatoire.adapters.sources.legacy_pipeline_reader import LEGACY_KINDS, LegacyPipelineReader
from observatoire.adapters.sources.media_reader import AudioRuns, HearingCache, MediaReader
from observatoire.adapters.sources.mieuxvoter_roster import MieuxVoterRoster
from observatoire.adapters.sources.own_words_signals import OwnWordsSignals
from observatoire.adapters.sources.pdf_reader import PdfReader
from observatoire.adapters.sources.roster_list_signals import RosterListSignals
from observatoire.adapters.sources.rss_reader import RssReader
from observatoire.adapters.sources.social_reader import SocialReader
from observatoire.adapters.sources.transcript_reader import TranscriptReader
from observatoire.adapters.sources.youtube_reader import (
    TRANSCRIPT_ACTOR,
    Screened,
    SetAside,
    TranscriptCache,
    Video,
    VideoLedger,
    YoutubeApi,
    YoutubeReader,
    video_id,
)
from observatoire.adapters.storage.discarding_store import DiscardingAnnotationStore
from observatoire.adapters.storage.sqlite_repository import SqliteRepository
from observatoire.adapters.system_clock import SystemClock
from observatoire.adapters.web.refresh_job import RefreshJob
from observatoire.adapters.web.server import serve
from observatoire.application.annotate_documents import AnnotateDocuments
from observatoire.application.build_register import BuildRegister
from observatoire.application.check_consistency import CheckConsistency
from observatoire.application.collect_daily import CollectDaily
from observatoire.application.frame_statements import FrameStatements, FramingReport
from observatoire.application.inspect_corpus import InspectCorpus
from observatoire.application.score_statements import ScoreStatements
from observatoire.application.segment_documents import SegmentDocuments
from observatoire.application.track_roster import TrackRoster, resolve_all
from observatoire.application.watch_changes import WatchChanges
from observatoire.config.registry import (
    CrawlerSettings,
    Registry,
    SocialSettings,
    YoutubeSettings,
    load_registry,
)
from observatoire.config.settings import Settings
from observatoire.domain.annotation import AnnotationReport
from observatoire.domain.errors import ConfigurationError
from observatoire.domain.models import (
    CandidacyStatus,
    CollectionReport,
    RawDocument,
    SegmentationReport,
    Source,
)
from observatoire.domain.ports import (
    CandidacySignals,
    Clock,
    Diarizer,
    LLMClient,
    SourceReader,
    SpeechCheck,
    VoiceNamer,
)
from observatoire.domain.register import Register
from observatoire.domain.roster import Confidence
from observatoire.domain.watch import needs_review
from observatoire.observability.logging import configure_logging
from observatoire.observability.usage_tracker import BufferedUsage, UsageRecordingClient
from observatoire.services.ai_relevance import TermRelevanceFilter
from observatoire.services.annotation_gates import AnnotationGates
from observatoire.services.candidate_matcher import AliasMatcher
from observatoire.services.robots_policy import RobotsPolicy
from observatoire.services.segmentation import ParagraphSegmenter

Handler = Callable[[argparse.Namespace, Settings, Registry], int]
PROMPT = "classify_dimension.v1"
LLM_CHOICES = ("fake", "mistral", "recorded", "batch")


def main(argv: Sequence[str] | None = None) -> int:
    """Console entry point declared in pyproject.toml."""
    args = _parser().parse_args(argv)
    settings = Settings()
    configure_logging(settings.log_level)
    try:
        registry = load_registry(settings.config_dir)
    except ConfigurationError as error:
        print(f"Configuration invalide : {error}", file=sys.stderr)
        return 2
    handler: Handler = args.handler
    return handler(args, settings, registry)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="observatoire", description="Observatoire IA 2027 : collecte et corpus brut."
    )
    commands = parser.add_subparsers(required=True, metavar="commande")
    collect = commands.add_parser("collect", help="collecte les sources actives (réseau requis)")
    collect.add_argument(
        "--since",
        type=date.fromisoformat,
        help="AAAA-MM-JJ ; jamais avant le début de la fenêtre de collecte (config/sources.yaml)",
    )
    collect.add_argument("--source-id", action="append", dest="source_ids", help="répétable")
    collect.add_argument(
        "--full-window",
        action="store_true",
        help="réseaux sociaux : toute la fenêtre de collecte, pas seulement les derniers jours",
    )
    collect.add_argument(
        "--media-hearings",
        type=int,
        help="médias : vidéos à écouter au plus dans ce passage (0 : seulement celles déjà"
        " écoutées) ; défaut : media.max_hearings_per_run",
    )
    collect.set_defaults(handler=_collect)
    hear = commands.add_parser(
        "media-hear",
        help="médias : écoute les vidéos retenues, les débats d'abord (payant : Apify, Mistral)",
    )
    hear.add_argument("--limit", type=int, required=True, help="vidéos à écouter au plus")
    hear.add_argument(
        "--videos",
        nargs="+",
        metavar="ID",
        help="seulement ces vidéos YouTube, sans passer les filtres (ex. : reprendre des"
        " téléchargements faits avec une autre clé Apify)",
    )
    hear.set_defaults(handler=_media_hear)
    commands.add_parser(
        "media-sources", help="médias : identifiants des sources, un par ligne (gratuit)"
    ).set_defaults(handler=_media_sources)
    scan = commands.add_parser(
        "youtube-scan",
        help="chaînes YouTube : vidéos retenues ou écartées par les filtres gratuits (gratuit)",
    )
    scan.add_argument("--source-id", action="append", dest="source_ids", help="répétable")
    scan.add_argument("--examples", type=int, default=4, help="exemples de titres par chaîne")
    scan.add_argument("--media", action="store_true", help="seulement les chaînes des médias")
    scan.set_defaults(handler=_youtube_scan)
    legacy = commands.add_parser(
        "import-legacy", help="importe la base de la version précédente (branche daily)"
    )
    legacy.add_argument("--database", type=Path, default=Path("data/raw/legacy-daily.db"))
    legacy.set_defaults(handler=_import_legacy)
    segment = commands.add_parser("segment", help="découpe les documents collectés en passages")
    segment.add_argument(
        "--rebuild",
        action="store_true",
        help="tout redécouper, même si les règles n'ont pas changé",
    )
    segment.set_defaults(handler=_segment)
    corpus = commands.add_parser("corpus", help="écrit la vue HTML du corpus brut")
    corpus.add_argument("--out", type=Path, default=Path("data/reports/corpus.html"))
    corpus.add_argument(
        "--fragment",
        action="store_true",
        help="sans <html>/<head>/<body>, pour un hôte qui les ajoute",
    )
    corpus.set_defaults(handler=_corpus)
    _add_annotate(commands)
    frame = commands.add_parser(
        "frame", help="opportunité ou menace : le cadrage de chaque déclaration publiée"
    )
    frame.add_argument("--limit", type=int, help="nombre maximal de déclarations envoyées")
    frame.add_argument("--workers", type=int, default=4, help="appels au modèle en parallèle")
    frame.set_defaults(handler=_frame)
    score = commands.add_parser(
        "score", help="note chaque déclaration publiée sur les échelles de config/scoring.yaml"
    )
    score.add_argument("--limit", type=int, help="nombre maximal de déclarations envoyées")
    score.add_argument("--workers", type=int, default=24, help="appels au modèle en parallèle")
    score.set_defaults(handler=_score)
    consistency = commands.add_parser(
        "consistency",
        help="renote un échantillon de déclarations publiées et compare, sans rien enregistrer",
    )
    consistency.add_argument("--sample", type=int, default=200, help="déclarations renotées")
    consistency.add_argument("--seed", type=int, default=2027, help="tirage reproductible")
    consistency.add_argument("--workers", type=int, default=8, help="appels au modèle en parallèle")
    consistency.set_defaults(handler=_consistency)
    register = commands.add_parser("register", help="construit le site du registre public")
    register.add_argument("--out", type=Path, default=Path("data/site"))
    register.add_argument("--template", type=Path, default=Path("web/registre"))
    register.set_defaults(handler=_register)
    watch = commands.add_parser(
        "watch", help="veille : candidats et sujets à examiner (propose, ne modifie rien)"
    )
    watch.add_argument("--out", type=Path, default=Path("data/reports/veille.md"))
    watch.set_defaults(handler=_watch)
    roster = commands.add_parser(
        "roster", help="candidatures : lit les sources, garde l'historique, signale les écarts"
    )
    roster.add_argument("--out", type=Path, default=Path("data/reports/candidatures.md"))
    roster.set_defaults(handler=_roster)
    usage = commands.add_parser("usage", help="tokens consommés par étape et par modèle")
    usage.set_defaults(handler=_usage)
    _add_web(commands)
    return parser


def _add_web(commands: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:
    web = commands.add_parser(
        "web", help="sert le site et son bouton « Actualiser » (lance scripts/daily.sh)"
    )
    web.add_argument("--host", default="0.0.0.0")  # inside a container: all interfaces
    web.add_argument("--port", type=int, default=8000)
    web.add_argument("--site", type=Path, default=Path("data/site"))
    web.add_argument("--update-command", default="scripts/daily.sh")
    web.set_defaults(handler=_web)


def _web(args: argparse.Namespace, settings: Settings, registry: Registry) -> int:
    job = RefreshJob(
        command=[args.update_command],
        workdir=Path.cwd(),
        state_path=settings.database_path.parent / "refresh.json",
        log_path=settings.database_path.parent / "logs" / "refresh.log",
        last_update_path=settings.database_path.parent / "last-update.json",
        cooldown=timedelta(minutes=settings.refresh_cooldown_minutes),
        clock=SystemClock(),
    )
    print(f"Registre servi sur http://{args.host}:{args.port} (site : {args.site})")
    serve(args.site, job, host=args.host, port=args.port)
    return 0


def _add_annotate(commands: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:
    annotate = commands.add_parser(
        "annotate", help="repère et classe les déclarations sur l'IA, passage par passage"
    )
    annotate.add_argument(
        "--llm",
        choices=LLM_CHOICES,
        help="fake | mistral | recorded (rejoue --responses) | batch (écrit --batch-out) ;"
        " défaut : LLM_PROVIDER",
    )
    annotate.add_argument("--responses", type=Path, help="réponses enregistrées (JSONL)")
    annotate.add_argument(
        "--batch-out", type=Path, default=Path("data/llm/requests.jsonl"), help="requêtes (JSONL)"
    )
    annotate.add_argument("--limit", type=int, help="nombre maximal de passages envoyés")
    annotate.add_argument(
        "--workers", type=int, default=8, help="appels au modèle en parallèle (Mistral)"
    )
    annotate.add_argument(
        "--rebuild",
        action="store_true",
        help="réannoter ce qui l'est déjà (après un changement du filtre ou des contrôles)",
    )
    annotate.set_defaults(handler=_annotate)


def _collect(args: argparse.Namespace, settings: Settings, registry: Registry) -> int:
    # Only the people the register shows: someone who withdrew or never declared is no
    # longer read (their stored texts stay). config/candidates.yaml brings them back.
    shown = {c.id for c in registry.candidates if c.on_register}
    sources = _selected([s for s in registry.sources if s.candidate_id in shown], args.source_ids)
    if sources is None:
        print(f"Source inconnue ou désactivée parmi : {args.source_ids}", file=sys.stderr)
        return 2
    clock = SystemClock()
    crawler = registry.crawler
    headers = {"User-Agent": crawler.user_agent}
    with (
        httpx.Client(headers=headers, timeout=crawler.timeout_seconds) as client,
        closing(SqliteRepository(settings.database_path)) as repository,
    ):
        token = settings.apify_token.get_secret_value() if settings.apify_token else None
        documents = repository.list_documents()
        usage = BufferedUsage()
        readers = _live_readers(
            client,
            crawler,
            clock,
            settings.config_dir,
            social=registry.social,
            apify_token=token,
            full_window=args.full_window,
            last_stored=_last_stored(documents),
        )
        readers["youtube"] = _youtube_reader(
            client,
            clock,
            settings,
            registry,
            documents=documents,
            full_window=args.full_window,
            speech_check=_speech_check(settings, clock, usage),
        )
        readers["media"] = _media_reader(
            client,
            clock,
            settings,
            registry,
            documents=documents,
            full_window=args.full_window,
            diarizer=_diarizer(settings),
            namer=_voice_namer(settings, clock, usage),
            max_new_hearings=registry.media.max_hearings_per_run
            if args.media_hearings is None
            else args.media_hearings,
        )
        use_case = CollectDaily(
            readers,
            repository,
            repository,
            clock,
            near_duplicate_similarity=registry.collection.near_duplicate_similarity,
        )
        since = effective_since(args.since, registry.collection.since)
        report = use_case.run(sources, run_id=_run_id("collect", clock), since=since)
        usage.flush(repository)
    _print_report(report)
    # Some sources down is a normal morning. All of them down (no network, proxy, DNS), or
    # every source of one kind (an expired Apify or YouTube key), is an outage worth a
    # non-zero exit, so the daily summary says ÉCHEC rather than ok.
    down = report.kinds_down({s.id: s.kind for s in sources})
    if down:
        print(f"  EN PANNE : toutes les sources de type {', '.join(down)} ont échoué")
    everything = bool(report.outcomes) and len(report.failed_sources) == len(report.outcomes)
    return 1 if down or everything else 0


def _import_legacy(args: argparse.Namespace, settings: Settings, registry: Registry) -> int:
    clock = SystemClock()
    reader = LegacyPipelineReader(args.database)
    readers: dict[str, SourceReader] = {kind: reader for kind in LEGACY_KINDS}
    with closing(SqliteRepository(settings.database_path)) as repository:
        use_case = CollectDaily(
            readers,
            repository,
            repository,
            clock,
            near_duplicate_similarity=registry.collection.near_duplicate_similarity,
        )
        # Every configured source, disabled ones included: `enabled` governs live runs.
        report = use_case.run(
            registry.sources,
            run_id=_run_id("import-legacy", clock),
            since=registry.collection.since,
        )
    _print_report(report)
    return 0


def _segment(args: argparse.Namespace, settings: Settings, registry: Registry) -> int:
    segmenter = ParagraphSegmenter(registry.segmentation)
    matcher = AliasMatcher(registry.candidates)
    with closing(SqliteRepository(settings.database_path)) as repository:
        use_case = SegmentDocuments(repository, repository, segmenter, matcher)
        report = use_case.run(
            registry.sources, rebuild=args.rebuild, since=registry.collection.since
        )
    _print_segmentation(report)
    return 0


def _corpus(args: argparse.Namespace, settings: Settings, registry: Registry) -> int:
    clock = SystemClock()
    matcher = AliasMatcher(registry.candidates)
    with closing(SqliteRepository(settings.database_path)) as repository:
        use_case = InspectCorpus(repository, repository, matcher, clock, segments=repository)
        overview = use_case.build(
            registry.candidates, registry.sources, since=registry.collection.since
        )
    args.out.parent.mkdir(parents=True, exist_ok=True)
    renderer = CorpusHtmlRenderer(standalone=not args.fragment)
    args.out.write_text(renderer.render(overview), encoding="utf-8")
    print(f"Vue du corpus écrite dans {args.out}")
    return 0


def _annotate(args: argparse.Namespace, settings: Settings, registry: Registry) -> int:
    clock = SystemClock()
    taxonomy = registry.taxonomy
    with (
        httpx.Client(timeout=settings.llm_timeout_seconds) as http,
        closing(SqliteRepository(settings.database_path)) as repository,
    ):
        client = _llm_client(args, settings, http)
        if client is None:
            return 2
        dry_run = isinstance(client, FakeLLMClient | BatchRequestWriter)
        if isinstance(client, FakeLLMClient):
            print("Faux annotateur (LLM_PROVIDER=fake) : essai à blanc, rien n'est enregistré.")
        usage = BufferedUsage()
        if not dry_run:
            client = UsageRecordingClient(client, usage, clock, "annotate")
        annotator = LLMAnnotator(
            client, PromptTemplate(PROMPT, taxonomy.dimensions), taxonomy.dimension_ids
        )
        use_case = AnnotateDocuments(
            corpus=repository,
            segments=repository,
            store=DiscardingAnnotationStore() if dry_run else repository,
            annotator=annotator,
            relevance=TermRelevanceFilter(taxonomy.relevance),
            reviewer=AnnotationGates(taxonomy.dimension_ids, taxonomy.gates),
            clock=clock,
            # Recorded answers and batch files stay in order, one call at a time.
            workers=args.workers if (args.llm or settings.llm_provider) == "mistral" else 1,
        )
        report = use_case.run(
            registry.candidates,
            registry.sources,
            since=registry.collection.since,
            limit=args.limit,
            rebuild=args.rebuild,
            covered_by=registry.publication.verified_annotators,
        )
        usage.flush(repository)
    _print_annotation(report)
    if isinstance(client, BatchRequestWriter):
        args.batch_out.parent.mkdir(parents=True, exist_ok=True)
        lines = client.lines()
        args.batch_out.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")
        print(f"{len(lines)} requête(s) écrite(s) dans {args.batch_out}")
    # Passages with no usable answer are retried tomorrow, but today's run must not read
    # "ok": an expired key fails every passage, and this is the only place it shows.
    # Only a live model can fail: a batch defers every passage on purpose, and a passage
    # with no recorded answer waits, by design. The first start of a server replays
    # recorded answers and builds the site only if this returns 0.
    live = (args.llm or settings.llm_provider) == "mistral"
    return 1 if live and report.failed else 0


def _frame(args: argparse.Namespace, settings: Settings, registry: Registry) -> int:
    if settings.llm_provider != "mistral" or not settings.mistral_model:
        print("Cadrage : LLM_PROVIDER=mistral et MISTRAL_MODEL requis (.env)", file=sys.stderr)
        return 2
    if settings.mistral_api_key is None:
        print("MISTRAL_API_KEY n'est pas défini (.env)", file=sys.stderr)
        return 2
    clock = SystemClock()
    usage = BufferedUsage()
    with (
        httpx.Client(timeout=settings.llm_timeout_seconds) as http,
        closing(SqliteRepository(settings.database_path)) as repository,
    ):
        register = BuildRegister(
            corpus=repository,
            segments=repository,
            annotations=repository,
            relevance=TermRelevanceFilter(registry.taxonomy.relevance),
            clock=clock,
        ).build(
            registry.candidates,
            registry.sources,
            registry.taxonomy.dimensions,
            since=registry.collection.since,
            verified=registry.publication.verified_annotators,
            excluded=registry.publication.excluded_urls,
        )
        client = MistralClient(
            http, api_key=settings.mistral_api_key.get_secret_value(), model=settings.mistral_model
        )
        framer = LLMFramer(UsageRecordingClient(client, usage, clock, "frame"))
        report = FrameStatements(framer, repository, clock, workers=args.workers).run(
            register.entries,
            {c.id: c.name for c in registry.candidates},
            {d.id: d.label_en for d in registry.taxonomy.dimensions},
            limit=args.limit,
        )
        usage.flush(repository)
    _print_framing(report)
    return 1 if report.failed else 0


def _score(args: argparse.Namespace, settings: Settings, registry: Registry) -> int:
    return _with_scorer(args, settings, registry, step="score", then=_score_all)


def _consistency(args: argparse.Namespace, settings: Settings, registry: Registry) -> int:
    return _with_scorer(args, settings, registry, step="consistency", then=_check_consistency)


@dataclass(frozen=True)
class _Scoring:
    registry: Registry
    register: Register
    scorer: LLMScorer
    repository: SqliteRepository


def _with_scorer(
    args: argparse.Namespace,
    settings: Settings,
    registry: Registry,
    *,
    step: str,
    then: Callable[[argparse.Namespace, _Scoring], int],
) -> int:
    """The published register and the configured scorer, for `score` and `consistency`."""
    if settings.llm_provider != "mistral" or not settings.mistral_model:
        print("Notation : LLM_PROVIDER=mistral et MISTRAL_MODEL requis (.env)", file=sys.stderr)
        return 2
    if settings.mistral_api_key is None:
        print("MISTRAL_API_KEY n'est pas défini (.env)", file=sys.stderr)
        return 2
    if not registry.scoring.scales:
        print("Aucune échelle dans config/scoring.yaml : rien à noter.")
        return 0
    clock = SystemClock()
    usage = BufferedUsage()
    with (
        httpx.Client(timeout=settings.llm_timeout_seconds) as http,
        closing(SqliteRepository(settings.database_path)) as repository,
    ):
        register = BuildRegister(
            corpus=repository,
            segments=repository,
            annotations=repository,
            relevance=TermRelevanceFilter(registry.taxonomy.relevance),
            clock=clock,
        ).build(
            registry.candidates,
            registry.sources,
            registry.taxonomy.dimensions,
            since=registry.collection.since,
            verified=registry.publication.verified_annotators,
            excluded=registry.publication.excluded_urls,
        )
        client = MistralClient(
            http, api_key=settings.mistral_api_key.get_secret_value(), model=settings.mistral_model
        )
        scorer = LLMScorer(
            UsageRecordingClient(client, usage, clock, step), registry.scoring.scales
        )
        try:
            return then(args, _Scoring(registry, register, scorer, repository))
        finally:
            usage.flush(repository)


def _score_all(args: argparse.Namespace, run: _Scoring) -> int:
    registry, register, scorer = run.registry, run.register, run.scorer
    scales = registry.scoring.scales
    report = ScoreStatements(
        scorer, run.repository, SystemClock(), scales=[s.id for s in scales], workers=args.workers
    ).run(
        register.entries,
        {c.id: c.name for c in registry.candidates},
        {d.id: d.label_en for d in registry.taxonomy.dimensions},
        limit=args.limit,
    )
    print(f"Notation {report.scorer_version}")
    print(
        f"  {report.statements} déclaration(s), {report.already_scored} déjà notée(s),"
        f" {report.scored} notée(s) maintenant, {report.failed} sans réponse,"
        f" {report.pending} en attente"
    )
    for scale, count in sorted(report.kept.items()):
        print(f"    {scale:14} {count} score(s) gardé(s), {report.dropped.get(scale, 0)} écarté(s)")
    return 1 if report.failed else 0


def _check_consistency(args: argparse.Namespace, run: _Scoring) -> int:
    """Nothing is saved but the usage: the published scores stay as they are."""
    registry, register, scorer = run.registry, run.register, run.scorer
    report = CheckConsistency(
        scorer, SystemClock(), scales=[s.id for s in registry.scoring.scales], workers=args.workers
    ).run(
        register.entries,
        {c.id: c.name for c in registry.candidates},
        {d.id: d.label_en for d in registry.taxonomy.dimensions},
        sample=args.sample,
        seed=args.seed,
    )
    print(f"Constance de la notation {report.scorer_version}")
    print(f"  {report.sampled} déclaration(s) renotée(s), {report.failed} sans réponse")
    head = f"{'échelle':14} {'comparées':>9} {'identiques':>10} {'±1 point':>9}"
    print(f"    {head} {'écart moyen':>12}")
    for scale, found in report.scales.items():
        print(
            f"    {scale:14} {found.compared:>9} {found.exact_share:>10.0%}"
            f" {found.within_one_share:>9.0%} {found.mean_gap:>12.2f}"
            + (f"   ({found.only_once} notée(s) une seule fois)" if found.only_once else "")
        )
    return 1 if report.failed else 0


def _print_framing(report: FramingReport) -> None:
    print(f"Cadrage {report.framer_version}")
    print(
        f"  {report.statements} déclaration(s), {report.already_framed} déjà cadrée(s),"
        f" {sum(report.framed.values())} cadrée(s) maintenant, {report.failed} sans réponse,"
        f" {report.pending} en attente"
    )
    for framing, count in sorted(report.framed.items()):
        print(f"    {framing.value:12} {count}")
    if report.rejected:
        print(
            f"  {report.rejected} indice(s) introuvable(s) dans la citation : gardée(s) en « none »"
        )


def _llm_client(
    args: argparse.Namespace, settings: Settings, http: httpx.Client
) -> LLMClient | None:
    choice = args.llm or settings.llm_provider
    if choice == "recorded":
        if args.responses is None or not args.responses.is_file():
            print("--llm recorded demande --responses <fichier JSONL>", file=sys.stderr)
            return None
        return RecordedLLMClient(load_answers(args.responses))
    if choice == "fake":
        return FakeLLMClient()
    if not settings.mistral_model:
        print("MISTRAL_MODEL n'est pas défini (.env)", file=sys.stderr)
        return None
    if choice == "batch":
        return BatchRequestWriter(settings.mistral_model)
    if settings.mistral_api_key is None:
        print("MISTRAL_API_KEY n'est pas défini (.env)", file=sys.stderr)
        return None
    key = settings.mistral_api_key.get_secret_value()
    return MistralClient(http, api_key=key, model=settings.mistral_model)


def _register(args: argparse.Namespace, settings: Settings, registry: Registry) -> int:
    if not (args.template / "index.html").is_file():
        print(f"Gabarit du site introuvable : {args.template}/index.html", file=sys.stderr)
        return 2
    with closing(SqliteRepository(settings.database_path)) as repository:
        use_case = BuildRegister(
            corpus=repository,
            segments=repository,
            annotations=repository,
            relevance=TermRelevanceFilter(registry.taxonomy.relevance),
            clock=SystemClock(),
        )
        register = use_case.build(
            registry.candidates,
            registry.sources,
            registry.taxonomy.dimensions,
            since=registry.collection.since,
            verified=registry.publication.verified_annotators,
            excluded=registry.publication.excluded_urls,
            framings=repository.list_framings(),
            scores=repository.list_scores(),
        )
        roster = resolve_all(repository, registry.candidates, alert_from=_alert_from(registry))
    script = RegisterDataScript(
        registry.scoring.scales,
        registry.scoring.min_statements,
        candidacies=roster.states,
        rules=registry.scoring.rules,
    )
    page = write_site(args.template, args.out, script.render(register))
    tracked = sum(1 for c in register.candidates if c.monitored)
    verified = sum(1 for e in register.entries if e.verified)
    print(
        f"Registre : {len(register.entries)} déclaration(s) dont {verified} vérifiée(s),"
        f" {len(register.candidates)} candidat(s) dont {tracked} suivi(s),"
        f" {sum(register.pending.values())} passage(s) en attente"
    )
    for version in register.annotators:
        print(f"  annotateur : {version}")
    if register.left_out:
        print(f"  Hors registre : {', '.join(c.name for c in register.left_out)}")
    print(f"Site écrit dans {page}")
    return 0


def _watch(args: argparse.Namespace, settings: Settings, registry: Registry) -> int:
    clock = SystemClock()
    crawler = registry.crawler
    headers = {"User-Agent": crawler.user_agent}
    with (
        httpx.Client(headers=headers, timeout=crawler.timeout_seconds) as client,
        closing(SqliteRepository(settings.database_path)) as repository,
    ):
        policy = RobotsPolicy(crawler.user_agent, crawler.min_delay_seconds, robots_fetcher(client))
        roster = MieuxVoterRoster(
            PoliteHttpClient(client, policy, crawler.max_redirects),
            registry.watch.roster.url,
            registry.watch.roster.label,
        )
        use_case = WatchChanges(
            roster=roster,
            corpus=repository,
            segments=repository,
            annotations=repository,
            relevance=TermRelevanceFilter(registry.taxonomy.relevance),
            clock=clock,
        )
        report = use_case.run(
            registry.candidates,
            registry.sources,
            registry.watch.topics,
            threshold=registry.watch.topic_threshold,
            min_candidates=registry.watch.topic_min_candidates,
            since=registry.collection.since,
            verified=registry.publication.verified_annotators,
        )
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(WatchMarkdown().render(report), encoding="utf-8")
    flagged = sum(
        needs_review(s, report.topic_threshold, report.topic_min_candidates)
        for s in report.topic_signals
    )
    print(
        f"Veille : {len(report.candidate_leads)} piste(s) candidat, {flagged} sujet(s) à examiner,"
        f" {report.pending_passages} passage(s) en attente ; écrite dans {args.out}"
    )
    if report.roster_error:
        print(f"  liste extérieure illisible : {report.roster_error}")
    return 0


def _roster(args: argparse.Namespace, settings: Settings, registry: Registry) -> int:
    crawler = registry.crawler
    settings_roster = registry.watch.roster
    with (
        httpx.Client(
            headers={"User-Agent": crawler.user_agent}, timeout=crawler.timeout_seconds
        ) as client,
        closing(SqliteRepository(settings.database_path)) as repository,
    ):
        policy = RobotsPolicy(crawler.user_agent, crawler.min_delay_seconds, robots_fetcher(client))
        outside = MieuxVoterRoster(
            PoliteHttpClient(client, policy, crawler.max_redirects),
            settings_roster.url,
            settings_roster.label,
        )
        signals: list[CandidacySignals] = [
            RosterListSignals(
                outside,
                source_id=settings_roster.id,
                url=settings_roster.url,
                confidence=Confidence[settings_roster.confidence.upper()],
            ),
            OwnWordsSignals(
                repository,
                registry.sources,
                {CandidacyStatus(k): v for k, v in registry.watch.candidacy.own_words.items()},
            ),
        ]
        reading = TrackRoster(signals=signals, store=repository, clock=SystemClock()).run(
            registry.candidates, alert_from=_alert_from(registry)
        )
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(render_candidacy_note(reading), encoding="utf-8")
    alerts = [s for s in reading.states if s.alert]
    print(
        f"Candidatures : {reading.new_observations} observation(s) nouvelle(s),"
        f" {len(alerts)} écart(s) affiché(s), {sum(len(s.leads) for s in reading.states)}"
        f" piste(s), {len(reading.unlisted)} déclaré(s) hors liste ; écrit dans {args.out}"
    )
    for state in alerts:
        if state.alert is None:
            continue
        seen = state.alert.observation
        day = seen.effective_on or "date non précisée"
        print(f"  ÉCART {state.candidate_id} : {seen.status.value} le {day} ({seen.source_id})")
    # A source that could not be read is a failure the morning summary must show.
    return 1 if reading.failed_sources else 0


def _alert_from(registry: Registry) -> Confidence:
    return Confidence[registry.watch.candidacy.alert_from.upper()]


def _usage(args: argparse.Namespace, settings: Settings, registry: Registry) -> int:
    with closing(SqliteRepository(settings.database_path)) as repository:
        totals = repository.usage_totals()
    if not totals:
        print("Aucun appel enregistré.")
    for step, model, calls, tokens_in, tokens_out in totals:
        print(
            f"  {step:10} {model:40} {calls:5} appels  {tokens_in:9} entrée  {tokens_out:9} sortie"
        )
    return 0


def _live_readers(
    client: httpx.Client,
    crawler: CrawlerSettings,
    clock: Clock,
    config_dir: Path,
    *,
    social: SocialSettings,
    apify_token: str | None,
    full_window: bool = False,
    last_stored: Mapping[str, datetime] | None = None,
) -> dict[str, SourceReader]:
    policy = RobotsPolicy(crawler.user_agent, crawler.min_delay_seconds, robots_fetcher(client))
    http = PoliteHttpClient(client, policy, crawler.max_redirects)
    extractor = TrafilaturaExtractor(crawler.min_text_chars)
    return {
        "rss": RssReader(http, extractor, clock),
        "page": HtmlPageReader(http, extractor, clock),
        "pdf": PdfReader(http, clock),
        "assemblee_nationale": AssembleeNationaleReader(http, clock),
        "transcript": TranscriptReader(config_dir, clock),
        "social": SocialReader(
            ApifyClient(
                client,
                apify_token,
                max_charge_usd=social.max_charge_usd,
                timeout_seconds=social.timeout_seconds,
            ),
            client,
            clock,
            daily_max_items=social.daily_max_items,
            lookback_days=None if full_window else social.lookback_days,
            last_stored=last_stored,
            min_hours_between_reads=social.min_hours_between_reads,
        ),
    }


def _youtube_reader(
    client: httpx.Client,
    clock: Clock,
    settings: Settings,
    registry: Registry,
    *,
    documents: Sequence[RawDocument],
    full_window: bool = False,
    speech_check: SpeechCheck | None = None,
) -> YoutubeReader:
    youtube: YoutubeSettings = registry.youtube
    key = settings.youtube_api_key.get_secret_value() if settings.youtube_api_key else None
    return YoutubeReader(
        YoutubeApi(client, key),
        _apify(client, settings, registry),
        clock,
        speakers={c.id: c.name for c in registry.candidates},
        daily_max_items=youtube.daily_max_items,
        lookback_days=None if full_window else youtube.lookback_days,
        min_minutes=youtube.min_minutes,
        skip_titles=youtube.skip_titles,
        skip_titles_only=youtube.skip_titles_only,
        known_urls=[d.url for d in documents],
        stored_texts=_spoken_texts(registry, documents),
        speech_check=speech_check,
        set_aside=SetAside(settings.database_path.parent / "youtube-set-aside.json"),
        ledger=VideoLedger(settings.database_path.parent / "youtube-ledger.json"),
        cache=TranscriptCache(settings.database_path.parent / "youtube-transcripts"),
    )


def _media_reader(
    client: httpx.Client,
    clock: Clock,
    settings: Settings,
    registry: Registry,
    *,
    documents: Sequence[RawDocument],
    full_window: bool = False,
    diarizer: Diarizer | None = None,
    namer: VoiceNamer | None = None,
    max_new_hearings: int | None = None,
) -> MediaReader:
    media = registry.media
    key = settings.youtube_api_key.get_secret_value() if settings.youtube_api_key else None
    data = settings.database_path.parent
    return MediaReader(
        YoutubeApi(client, key),
        _apify(client, settings, registry),
        clock,
        speakers={c.id: f"{c.name} ({c.party})" for c in registry.candidates if c.on_register},
        daily_max_items=media.daily_max_items,
        lookback_days=None if full_window else media.lookback_days,
        min_minutes=media.min_minutes,
        keep_titles=media.keep_titles,
        any_title_minutes=media.any_title_minutes,
        skip_titles=media.skip_titles,
        group_titles=media.group_titles,
        known={(d.candidate_id, vid) for d in documents if (vid := video_id(d.url))},
        stored_texts=_spoken_texts(registry, documents),
        diarizer=diarizer,
        namer=namer,
        set_aside=SetAside(data / "youtube-set-aside.json"),
        ledger=VideoLedger(data / "youtube-ledger.json"),
        cache=HearingCache(data / "media-hearings"),
        runs=AudioRuns(data / "media-audio-runs.json"),
        max_new_hearings=max_new_hearings,
    )


def _media_sources(args: argparse.Namespace, settings: Settings, registry: Registry) -> int:
    for source in registry.sources:
        if source.kind == "media" and source.enabled:
            print(source.id)
    return 0


def _media_hear(args: argparse.Namespace, settings: Settings, registry: Registry) -> int:
    """Hears up to --limit media videos over the whole window, the debates first; the next
    `collect` keeps what they gave, at no cost."""
    clock = SystemClock()
    usage = BufferedUsage()
    with (
        httpx.Client(timeout=registry.crawler.timeout_seconds) as client,
        closing(SqliteRepository(settings.database_path)) as repository,
    ):
        reader = _media_reader(
            client,
            clock,
            settings,
            registry,
            documents=repository.list_documents(),
            full_window=True,
            diarizer=_diarizer(settings),
            namer=_voice_namer(settings, clock, usage),
            max_new_hearings=args.limit,
        )
        chosen: dict[str, tuple[Source, Video]] = {}
        media = [s for s in registry.sources if s.kind == "media" and s.enabled]
        if args.videos:
            key = settings.youtube_api_key
            api = YoutubeApi(client, key.get_secret_value() if key else None)
            for channel, video in api.videos(args.videos):
                source = next((s for s in media if s.options.get("channel") == channel), None)
                if source is not None and not reader.heard(video.id):
                    chosen[video.id] = (source, video)
            media = []
        for source in media:
            for screened in reader.screen(source, registry.collection.since):
                video = screened.video
                if (
                    screened.reason is None
                    and video.id not in chosen
                    and not reader.heard(video.id)
                ):
                    chosen[video.id] = (source, video)
        ranked = sorted(chosen.values(), key=lambda sv: reader.rank(sv[1]))[: args.limit]
        print(
            f"{len(chosen)} vidéo(s) à écouter ; {len(ranked)} maintenant, les débats d'abord",
            flush=True,
        )
        # Most of a hearing is waiting for Apify's download; Voxtral takes a few at a time.
        with ThreadPoolExecutor(max_workers=25) as pool:
            futures = {pool.submit(reader.hear, *sv): sv[1] for sv in ranked}
            for future in as_completed(futures):
                video, names = futures[future], future.result()
                state = (
                    ", ".join(names) if names else ("aucun candidat" if names == [] else "ÉCHEC")
                )
                print(
                    f"  {video.published_on} {video.seconds // 60:4d} min"
                    f"  {video.title[:70]}  -> {state}",
                    flush=True,
                )
        usage.flush(repository)
    return 0


def _apify(client: httpx.Client, settings: Settings, registry: Registry) -> ApifyClient:
    token = settings.apify_token.get_secret_value() if settings.apify_token else None
    return ApifyClient(
        client,
        token,
        max_charge_usd=registry.social.max_charge_usd,
        timeout_seconds=registry.social.timeout_seconds,
    )


def _spoken_texts(registry: Registry, documents: Sequence[RawDocument]) -> dict[str, list[str]]:
    """Candidate id -> their speeches and interviews already stored, any channel."""
    spoken = {s.id for s in registry.sources if s.kind in ("youtube", "media", "transcript")}
    stored: dict[str, list[str]] = {}
    for document in documents:
        if document.source_id in spoken:
            stored.setdefault(document.candidate_id, []).append(document.text)
    return stored


def _mistral(settings: Settings, timeout: float | None = None) -> MistralClient | None:
    if settings.llm_provider != "mistral" or not settings.mistral_model:
        return None
    if settings.mistral_api_key is None:
        return None
    http = httpx.Client(timeout=timeout or settings.llm_timeout_seconds)
    return MistralClient(
        http, api_key=settings.mistral_api_key.get_secret_value(), model=settings.mistral_model
    )


def _speech_check(settings: Settings, clock: Clock, usage: BufferedUsage) -> SpeechCheck | None:
    """The Mistral check of each video transcript; None without Mistral (videos then kept)."""
    client = _mistral(settings)
    return LLMSpeechCheck(UsageRecordingClient(client, usage, clock, "speech")) if client else None


def _diarizer(settings: Settings) -> Diarizer | None:
    """Voxtral, from the Mistral key; None without it (no media video is then heard)."""
    if settings.mistral_api_key is None:
        return None
    # Up to 20 minutes of audio per request: Voxtral takes a minute or two.
    http = httpx.Client(timeout=900)
    return VoxtralDiarizer(http, api_key=settings.mistral_api_key.get_secret_value())


def _voice_namer(settings: Settings, clock: Clock, usage: BufferedUsage) -> VoiceNamer | None:
    """Mistral naming each voice of a heard video; None without Mistral."""
    client = _mistral(settings, timeout=600)
    return LLMVoiceNamer(UsageRecordingClient(client, usage, clock, "voices")) if client else None


def _youtube_scan(args: argparse.Namespace, settings: Settings, registry: Registry) -> int:
    chosen = [s for s in registry.sources if s.kind in ("youtube", "media")]
    if args.media:
        chosen = [s for s in chosen if s.kind == "media"]
    if args.source_ids:
        chosen = [s for s in chosen if s.id in args.source_ids]
    if not chosen:
        print("Aucune source YouTube choisie.", file=sys.stderr)
        return 2
    clock = SystemClock()
    with (
        httpx.Client(timeout=registry.crawler.timeout_seconds) as client,
        closing(SqliteRepository(settings.database_path)) as repository,
    ):
        documents = repository.list_documents()
        readers: dict[str, YoutubeReader | MediaReader] = {
            "youtube": _youtube_reader(
                client, clock, settings, registry, documents=documents, full_window=True
            ),
            "media": _media_reader(
                client, clock, settings, registry, documents=documents, full_window=True
            ),
        }
        total = sum(
            _print_screened(
                source,
                readers[source.kind].screen(source, registry.collection.since),
                args.examples,
            )
            for source in chosen
        )
    print(f"\nÀ transcrire : {total} vidéos ({TRANSCRIPT_ACTOR}, environ 0,001 $ chacune).")
    return 0


def _print_screened(source: Source, screened: Sequence[Screened], examples: int) -> int:
    """Prints one channel's count; returns how many videos a full run would transcribe."""
    kept = [s.video for s in screened if s.reason is None]
    if source.kind == "media" and not kept:
        return 0  # a media channel is listed for every candidate: only those it covers
    reasons = Counter(s.reason for s in screened if s.reason)
    state = "" if source.enabled else " (désactivée)"
    print(f"\n{source.id}{state} : {len(screened)} vidéos, {len(kept)} à transcrire")
    for reason, n in reasons.most_common():
        print(f"    écartées, {reason} : {n}")
    for video in kept[:examples]:
        print(f"    + {video.published_on} {video.seconds // 60:3d} min  {video.title[:80]}")
    dropped = [s for s in screened if s.reason and s.reason != "déjà collectée"]
    for s in dropped[:examples]:
        print(f"    - {s.video.seconds // 60:3d} min  {s.video.title[:70]}  ({s.reason})")
    return min(len(kept), source.max_items)


def _last_stored(documents: Sequence[RawDocument]) -> dict[str, datetime]:
    """Source id -> when its latest stored document was fetched."""
    latest: dict[str, datetime] = {}
    for document in documents:
        if document.source_id not in latest or document.fetched_at > latest[document.source_id]:
            latest[document.source_id] = document.fetched_at
    return latest


def _selected(sources: Sequence[Source], ids: list[str] | None) -> list[Source] | None:
    enabled = [source for source in sources if source.enabled]
    if not ids:
        return enabled
    chosen = [source for source in enabled if source.id in ids]
    return chosen if len(chosen) == len(set(ids)) else None


def effective_since(requested: date | None, window_start: date) -> date:
    """`--since` can narrow the collection window, never widen it."""
    if requested is not None and requested < window_start:
        print(f"--since {requested} précède la fenêtre de collecte : {window_start} s'applique")
    return max(requested or window_start, window_start)


def _run_id(prefix: str, clock: Clock) -> str:
    return f"{prefix}-{clock.now():%Y%m%dT%H%M%SZ}"


def _print_report(report: CollectionReport) -> None:
    failed = len(report.failed_sources)
    print(
        f"{report.run_id} : {report.new_documents} nouveaux documents, {failed} source(s) en échec"
    )
    for outcome in report.outcomes:
        status = "ok" if outcome.status == "ok" else "ÉCHEC"
        counts = f"{outcome.fetched} lus, {outcome.new} nouveaux, {outcome.duplicates} doublons"
        if outcome.out_of_window:
            counts += f", {outcome.out_of_window} hors fenêtre"
        print(f"  {status:6} {outcome.source_id:42} {counts}")
        if outcome.error:
            print(f"         {outcome.error}")


def _print_segmentation(report: SegmentationReport) -> None:
    changed = [o for o in report.outcomes if o.resegmented]
    segments = sum(o.segments for o in changed)
    version = report.segmenter_version
    print(f"Segmenteur {version} : {len(changed)} source(s) découpée(s), {segments} segments")
    for outcome in report.outcomes:
        if not outcome.resegmented:
            print(f"  {outcome.source_id:42} inchangée")
            continue
        counts = f"{outcome.documents} documents, {outcome.segments} segments"
        print(
            f"  {outcome.source_id:42} {counts}, {outcome.empty_documents} sans contenu exploitable"
        )
        reasons = ", ".join(f"{reason.value} {n}" for reason, n in sorted(outcome.excluded.items()))
        if reasons:
            print(f"  {'':42} exclus : {reasons}")
    if report.unconfigured_documents:
        print(f"  {report.unconfigured_documents} document(s) d'une source non configurée, ignorés")
    if report.out_of_window_documents:
        print(f"  {report.out_of_window_documents} document(s) publiés avant la fenêtre, ignorés")


def _print_annotation(report: AnnotationReport) -> None:
    print(f"Annotateur {report.annotator_version}")
    print(
        f"  {report.segments_read} passages lus, {report.not_relevant} écartés par le filtre IA,"
        f" {report.already_annotated} déjà annotés"
    )
    print(
        f"  {report.annotated} annotés ({report.empty} sans déclaration),"
        f" {report.statements} déclaration(s) retenue(s), {report.failed} sans réponse,"
        f" {report.pending} en attente"
    )
    reasons = ", ".join(f"{reason.value} {n}" for reason, n in sorted(report.rejected.items()))
    if reasons:
        print(f"  propositions rejetées : {reasons}")
