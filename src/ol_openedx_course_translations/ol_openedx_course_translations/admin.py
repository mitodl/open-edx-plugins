"""Django admin configuration for course translations plugin."""

from collections import Counter
from statistics import fmean

from django.conf import settings
from django.contrib import admin, messages
from django.utils.html import format_html, format_html_join
from django.utils.safestring import mark_safe

from ol_openedx_course_translations.dubbing.api import (
    DubbingError,
    check_dubbable,
    course_language,
    requeue_stuck_or_failed,
)
from ol_openedx_course_translations.dubbing.conf import (
    config_error,
    dubbing_settings,
)
from ol_openedx_course_translations.dubbing.tasks import (
    dub_course_videos_task,
    swap_dubbed_videos_task,
)
from ol_openedx_course_translations.models import (
    CourseTranslationLog,
    DubbedVideo,
    DubbedVideoSwap,
    TranslationBenchmark,
    TranslationBenchmarkCandidate,
)
from ol_openedx_course_translations.utils.quality_report import (
    Candidate,
    build_comparative_rows,
    build_rows,
    pick_comparative_winner,
    rank_one_votes,
)

_HOW_IT_WORKS = mark_safe(
    "<details><summary>How this works</summary><ol>"
    "<li>Each translator → validator pair translated the block.</li>"
    "<li>Each judge scored every translation on its own, 1-10 for accuracy, "
    "fluency and terminology.</li>"
    "<li>The candidates placed best across judges went to a shortlist.</li>"
    "<li>Each judge ranked the shortlist side by side. The best average "
    "place wins; a tie for it names no winner.</li>"
    "</ol><p>A comparative-only run skips steps 2 and 3 and ranks every "
    "candidate.</p></details>"
)


def _criteria_values(score):
    """
    Return a score row's three criteria in render order, or None unless
    all three are there.

    The command writes all three or none; a hand-fixed row with some of them
    counts as unscored.
    """
    values = (score.accuracy, score.fluency, score.terminology)
    return values if None not in values else None


def _criteria(values):
    """Render the three criteria joined by slashes."""
    return "/".join(str(value) for value in values)


def _table(headers, rows):
    """Render a plain HTML table; cells are escaped unless already safe."""
    return format_html(
        "<table><tr>{}</tr>{}</table>",
        format_html_join("", "<th>{}</th>", ((header,) for header in headers)),
        format_html_join(
            "",
            "<tr>{}</tr>",
            (
                (format_html_join("", "<td>{}</td>", ((cell,) for cell in row)),)
                for row in rows
            ),
        ),
    )


def _verdict(comparative_rows, votes, ranking_judges):
    """State the comparative pass's winner, or why there is none, in a sentence."""
    winner, reason = pick_comparative_winner(comparative_rows)
    if winner is None:
        if comparative_rows:
            # Ranked rows with no winner can only mean a tie for first.
            best = comparative_rows[0].mean_rank
            reason = "the best average place is tied between " + ", ".join(
                str(row.candidate) for row in comparative_rows if row.mean_rank == best
            )
        return format_html("<p><b>No clear winner:</b> {}.</p>", reason)
    return format_html(
        "<p><b>Winner: {}</b><br>The judges ranked the candidates side by side. "
        "It had the best average place ({}), and {} of {} ranking {} ranked it "
        "alone in first.</p>",
        winner,
        f"{comparative_rows[0].mean_rank:.1f}",
        votes.get(winner, 0),
        ranking_judges,
        "judge" if ranking_judges == 1 else "judges",
    )


def _final_ranking(comparative_rows):
    """Render the comparative pass in the verdict's order."""
    judges = sorted({judge for row in comparative_rows for judge in row.positions})
    return format_html(
        "<h3>Final ranking</h3><p>The judges compared these side by side. "
        "Row 1 wins unless tied for first. Each judge column is the place "
        "it gave.</p>{}",
        _table(
            ("#", "Candidate", "Avg place", *judges),
            (
                (
                    index,
                    row.candidate,
                    f"{row.mean_rank:.1f}",
                    *(
                        f"#{row.positions[judge]:.0f}"
                        if judge in row.positions
                        else "—"
                        for judge in judges
                    ),
                )
                for index, row in enumerate(comparative_rows, start=1)
            ),
        ),
    )


def _initial_scoring(scoring_rows, overalls_by_judge, ratings, ranked):
    """Render every candidate's 1-10 overall from each judge."""
    judges = sorted(overalls_by_judge)

    def cell(judge, candidate):
        overall = overalls_by_judge[judge].get(candidate)
        if overall is None:
            # This judge was dropped, or never scored this arm.
            return "—"
        return format_html(
            "{}<br><small>{}</small>", f"{overall:.1f}", ratings[(judge, candidate)]
        )

    return format_html(
        "<h3>Initial scoring</h3><p>Each judge scored every candidate on its "
        "own, 1-10. Rows are sorted by avg place, not avg score. Avg place "
        "averages where each judge put the candidate among "
        "its own scores (ties share a place), so every judge counts equally; "
        "the best places went on to be ranked side by side. Under each score "
        "are its accuracy / fluency / terminology.</p>{}",
        _table(
            ("Candidate", "Avg place", "Avg score", *judges, "Ranked side by side"),
            (
                (
                    row.candidate,
                    f"{row.mean_rank:.1f}",
                    f"{row.mean_score:.2f}",
                    *(cell(judge, row.candidate) for judge in judges),
                    "✓" if row.candidate in ranked else "—",
                )
                for row in scoring_rows
            ),
        ),
    )


def _dubbing_problem(run, *, need_voice: bool) -> str | None:
    """Say why a run cannot be dubbed or swapped, so the admin sees it."""
    try:
        if need_voice:
            check_dubbable(run)
        else:
            course_language(run)
    except DubbingError as error:
        return str(error)
    return None


def _queue_for_target_runs(  # noqa: PLR0913
    modeladmin, request, queryset, task, label, *, precheck=False, **kwargs
):
    """Queue ``task`` once per distinct target run of the selected logs."""
    # These tasks only queue dubs or rewrite blocks (seconds); on the dubbing
    # queue they would wait behind every dub queued ahead of them.
    queue = dubbing_settings()["poll_queue"]
    runs = {log.target_course_key for log in queryset}
    if None in runs:
        runs.discard(None)
        modeladmin.message_user(
            request,
            "Some logs name no target run (older runs) and were skipped.",
            messages.WARNING,
        )
    for run in sorted(runs, key=str):
        problem = precheck and _dubbing_problem(
            run, need_voice=task is dub_course_videos_task
        )
        if problem:
            modeladmin.message_user(request, f"{run}: {problem}", messages.ERROR)
            runs.discard(run)
            continue
        task.apply_async(args=[str(run)], kwargs=kwargs, queue=queue)
    if runs:
        modeladmin.message_user(
            request,
            f"Queued {label} for: {', '.join(sorted(map(str, runs)))}. "
            "Progress is on the Dubbed videos page and in the worker logs.",
        )


class CourseTranslationLogAdmin(admin.ModelAdmin):
    """Admin interface for CourseTranslationLog model."""

    _common_fields = (
        "source_course_language",
        "target_course_language",
        "srt_provider_name",
        "srt_provider_model",
        "content_provider_name",
        "content_provider_model",
    )

    list_display = ("id", "source_course_id", *_common_fields, "created_at")
    list_filter = _common_fields
    readonly_fields = (
        "source_course_id",
        *_common_fields,
        "created_at",
        "command_stats",
    )
    search_fields = ("source_course_id",)
    actions = ("dub_videos", "redub_stale_videos", "swap_in_dubs", "undo_dub_swap")

    @admin.action(
        description="Dub and swap the target run's videos", permissions=("change",)
    )
    def dub_videos(self, request, queryset):
        """Queue dubs for videos with no dub or a failed one, then the swap."""
        _queue_for_target_runs(
            self, request, queryset, dub_course_videos_task, "dubbing", precheck=True
        )

    @admin.action(
        description="Dub and swap the target run's videos, re-dubbing stale ones",
        permissions=("change",),
    )
    def redub_stale_videos(self, request, queryset):
        """Queue dubs, also re-dubbing dubs made from an older transcript."""
        _queue_for_target_runs(
            self,
            request,
            queryset,
            dub_course_videos_task,
            "re-dubbing",
            precheck=True,
            force=True,
        )

    @admin.action(
        description="Swap the target run's videos to their dubs",
        permissions=("change",),
    )
    def swap_in_dubs(self, request, queryset):
        """Queue the swap to ready dubs."""
        _queue_for_target_runs(
            self, request, queryset, swap_dubbed_videos_task, "swap", precheck=True
        )

    @admin.action(
        description="Undo the dub swap on the target run", permissions=("change",)
    )
    def undo_dub_swap(self, request, queryset):
        """Queue restoring the source videos."""
        _queue_for_target_runs(
            self, request, queryset, swap_dubbed_videos_task, "undo", undo=True
        )


class TranslationBenchmarkCandidateInline(admin.TabularInline):
    """Candidates of a run: which pairings ran and why any were excluded."""

    model = TranslationBenchmarkCandidate
    verbose_name_plural = "Candidates (scores are in Results above)"
    extra = 0
    # The run can be deleted whole; dropping one candidate would silently
    # change its standings.
    can_delete = False
    # No candidate ModelAdmin is registered, so a change link would lead nowhere.
    show_change_link = False
    fields = ("translator", "validator_display", "error")
    readonly_fields = fields

    def get_queryset(self, request):
        """Skip the translated block: each one is large and none is shown."""
        return super().get_queryset(request).defer("translated_content")

    def has_add_permission(self, request, obj=None):  # noqa: ARG002
        """Deny adding rows: runs are produced by the command, never by hand."""
        return False

    @admin.display(description="Validator")
    def validator_display(self, candidate):
        """
        Render an empty validator as 'none' rather than a blank cell.

        Only runs made before validated-only candidates have such rows, and
        they must still read correctly.
        """
        return candidate.validator or "none"


class TranslationBenchmarkAdmin(admin.ModelAdmin):
    """One benchmark run and how its candidates placed: deletable, never editable."""

    list_display = (
        "id",
        "target_language",
        "benchmark_block_id",
        "created_at",
        "completed_at",
    )
    list_filter = ("target_language", "benchmark_block_id")
    readonly_fields = (
        "target_language",
        "benchmark_block_id",
        "comparative_only",
        "translators_arg",
        "judges_arg",
        "excluded_judges",
        "created_at",
        "updated_at",
        "completed_at",
        "report",
    )
    fieldsets = (
        (
            "Summary",
            {
                "fields": (
                    "target_language",
                    "benchmark_block_id",
                    "completed_at",
                    "excluded_judges",
                )
            },
        ),
        ("Results", {"fields": ("report",)}),
        (
            "Run settings",
            {
                "classes": ("collapse",),
                "fields": (
                    "comparative_only",
                    "translators_arg",
                    "judges_arg",
                    "created_at",
                    "updated_at",
                ),
            },
        ),
    )
    inlines = (TranslationBenchmarkCandidateInline,)

    def has_add_permission(self, request):  # noqa: ARG002
        """Deny adding rows, as on the inline."""
        return False

    def has_change_permission(self, request, obj=None):  # noqa: ARG002
        """Deny edits: results are a record of what happened."""
        return False

    @admin.display(description="Results")
    def report(self, run):
        """
        Render the verdict, then the comparative pass, then the scoring pass.

        The final ranking comes first and in the verdict's order, so its top
        row is the winner when there is one. The scoring pass follows in the
        order that picked the shortlist; a candidate can lead it and still lose
        head to head, which is why it is a separate table, not the headline.

        What the run set out to do is recorded on the run; what it actually
        produced is read from the rows, and this page renders the rows. The
        two can disagree (a restored dump, a hand-fixed row), so each table
        is shown when its rows exist, whatever ``comparative_only`` says.
        """
        overalls_by_judge: dict[str, dict[Candidate, float]] = {}
        ratings: dict[tuple[str, Candidate], str] = {}
        ranks_by_judge: dict[str, dict[Candidate, int]] = {}
        # Prefetched here rather than on the admin's queryset: that one also
        # feeds the changelist, which would then pull every run's candidates —
        # each carrying a whole translated block — to render a list of dates.
        # translated_content is deferred: a hundred arms carry a whole
        # translated block each and this page renders none of them.
        for candidate in run.candidates.defer("translated_content").prefetch_related(
            "scores"
        ):
            key = Candidate(candidate.translator, candidate.validator)
            for score in candidate.scores.all():
                if values := _criteria_values(score):
                    # A comparative-only run scores nothing, so its rows carry
                    # ranks and null criteria. Averaging those raises, which
                    # would make the run's own admin page unopenable.
                    overalls_by_judge.setdefault(score.judge, {})[key] = fmean(values)
                    ratings[(score.judge, key)] = _criteria(values)
                if score.comparative_rank is not None:
                    ranks_by_judge.setdefault(score.judge, {})[key] = (
                        score.comparative_rank
                    )

        comparative_rows = build_comparative_rows(ranks_by_judge)
        scoring_rows = build_rows(overalls_by_judge)
        if not comparative_rows and not scoring_rows:
            return "No scores recorded."

        votes = rank_one_votes(ranks_by_judge)
        sections = [_verdict(comparative_rows, votes, len(ranks_by_judge))]
        if comparative_rows:
            sections.append(_final_ranking(comparative_rows))
        if scoring_rows:
            ranked = {row.candidate for row in comparative_rows}
            sections.append(
                _initial_scoring(scoring_rows, overalls_by_judge, ratings, ranked)
            )
        sections.append(_HOW_IT_WORKS)
        return format_html_join("", "{}", ((section,) for section in sections))


class DubbedVideoAdmin(admin.ModelAdmin):
    """Dubs and their status: produced by tasks, never edited by hand."""

    list_display = (
        "source_edx_video_id",
        "language",
        "status",
        "version",
        "source_kind",
        "characters",
        "updated_at",
    )
    list_filter = ("language", "status", "source_kind")
    search_fields = ("source_edx_video_id", "dubbed_edx_video_id")
    readonly_fields = [f.name for f in DubbedVideo._meta.fields]  # noqa: SLF001
    actions = ("redub",)

    def has_add_permission(self, request):  # noqa: ARG002
        """Deny adding: dubs are created by the dub command or action."""
        return False

    def has_delete_permission(self, request, obj=None):  # noqa: ARG002
        """Deny deleting: blocks may still point at the dub's VAL video."""
        return False

    @admin.action(
        description="Re-dub the selected dubs (new speech is paid for)",
        permissions=("change",),
    )
    def redub(self, request, queryset):
        """Re-queue the selected dubs; transcoding ones get a fresh poll."""
        if error := config_error():
            self.message_user(request, error, messages.ERROR)
            return
        outcomes = Counter(requeue_stuck_or_failed(dub) for dub in queryset)
        self.message_user(request, f"Re-dub: {dict(outcomes)}")


class DubbedVideoSwapAdmin(admin.ModelAdmin):
    """Blocks switched to a dub, with their saved settings for undo."""

    list_display = ("usage_key", "course_id", "dubbed_video", "active", "created_at")
    list_filter = ("active",)
    list_select_related = ("dubbed_video",)
    search_fields = ("course_id", "usage_key")
    readonly_fields = [f.name for f in DubbedVideoSwap._meta.fields]  # noqa: SLF001

    def has_add_permission(self, request):  # noqa: ARG002
        """Deny adding: swaps are made by the swap command or action."""
        return False

    def has_delete_permission(self, request, obj=None):  # noqa: ARG002
        """Deny deleting: it would drop the settings undo restores."""
        return False


# Admin actions here publish course content and queue CMS tasks, so the pages
# exist only in Studio's admin.
if getattr(settings, "SERVICE_VARIANT", None) == "cms":
    admin.site.register(CourseTranslationLog, CourseTranslationLogAdmin)
    admin.site.register(TranslationBenchmark, TranslationBenchmarkAdmin)
    admin.site.register(DubbedVideo, DubbedVideoAdmin)
    admin.site.register(DubbedVideoSwap, DubbedVideoSwapAdmin)
