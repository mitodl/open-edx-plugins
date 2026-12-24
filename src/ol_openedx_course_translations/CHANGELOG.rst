Change Log
----------

..
   All enhancements and patches to ol_openedx_course_translations will be documented
   in this file.  It adheres to the structure of https://keepachangelog.com/ ,
   but in reStructuredText instead of Markdown (for ease of incorporation into
   Sphinx documentation and the PyPI description).

   This project adheres to Semantic Versioning (https://semver.org/).
.. There should always be an "Unreleased" section for changes pending release.

Unreleased
~~~~~~~~~~

[0.15.0] - 2026-12-23
~~~~~~~~~~~~~~~~~~~~~
Added
-----
- Dubbing a run (``dub_course_videos``, the admin dub actions,
  ``translate_course --dub``) also swaps the run's videos to their dubs once
  none of its dubs is in progress. ``--no-swap`` (on ``dub_course_videos``
  and ``translate_course --dub``) dubs without swapping, for checking first.

Changed
-------
- Dubbing refuses to start when ``COURSE_DUBBING_OPENROUTER_API_KEY`` or a
  required ``COURSE_DUBBING`` setting is missing; ``translate_course --dub``
  checks before translating.

[0.14.0] - 2026-12-16
~~~~~~~~~~~~~~~~~~~~~
Added
-----
- AI dubbing of translated runs: ``dub_course_videos`` speaks each video's
  translated subtitles with OpenRouter TTS and has AWS MediaConvert replace the
  audio (reading OVS's original over CloudFront), registering the result as
  a new VAL video; ``swap_dubbed_videos``
  (with ``--undo`` and ``--dry-run``) switches a run's blocks to their dubs.
  Both are also admin actions on translation logs.
- ``translate_course --only content|subtitles`` and ``--dub``. ``subtitles``
  re-translates a run's transcripts straight into VAL with no import.

Changed
-------
- Subtitles are translated a whole sentence at a time by default, with batches
  cut at sentence ends. ``COURSE_TRANSLATIONS_SENTENCE_LEVEL_SUBTITLES = False``
  restores cue-by-cue translation.
- ``translate_course`` redoes the dub swap after every import, since the import
  brings back the source videos.
- This plugin's admin pages are now only registered in Studio's admin.
- The default Gemini model is ``gemini-3.1-pro-preview``; Google retired
  ``gemini-3-pro-preview``.

[0.13.2] - 2026-12-03
~~~~~~~~~~~~~~~~~~~~~
Fixed
-----
- Each option of a dropdown is now translated on its own, and ``options`` and
  ``correct`` are rebuilt from the same positions. The LLM used to translate
  the whole option list at once, so a reordered list would have moved the
  graded answer to another option. The validation pass may no longer change a
  dropdown's ``options`` or ``correct`` at all.

[0.13.1] - 2026-12-03
~~~~~~~~~~~~~~~~~~~~~
Fixed
-----
- HTML pages no longer come out with mangled non-ASCII characters ("R²" as
  "RÂ²", "–" as "â€“"). The HTML parser was given UTF-8 bytes without being
  told their encoding, so it guessed Latin-1 for pages with no ``<meta
  charset>``. It garbled the source before translation, so it hit every
  language, and the LLM sometimes repaired it and sometimes kept it.
- The same for OLX ``.xml`` files that start with an ``<?xml ...
  encoding="iso-8859-1"?>`` declaration: the XML parser obeyed it although
  the text is always handed over as UTF-8.

[0.13.0] - 2026-11-30
~~~~~~~~~~~~~~~~~~~~~
Added
-----
- ``translate_course --yes`` skips the confirmation prompt, so the command can
  run with no one to answer it.

Fixed
-----
- A problem's expected answers (customresponse ``expect`` or ``answer``,
  non-regexp stringresponse ``answer`` and ``additional_answer``, including the
  older stringresponse ``_or_`` and text forms) stay untranslated where its
  text quotes them. A French run asked learners to type "oui" while the grader wanted "yes".
  If the LLM drops an answer, that text is left in the source language. The
  answer word stays in the source language everywhere in that problem's text,
  so with ``answer="true"`` the word "true" stays English while "false" is
  translated. An answer that only appears in an ``<answer>`` grader's code, or
  that inline markup splits (``<b>New</b> York``), isn't protected.
- The text of ``<answer>`` (Python graders), ``<grader_payload>`` and old-style
  ``<additional_answer>`` is no longer sent for translation. Feedback messages
  written inside an ``<answer>`` grader now stay in the source language. Text
  right after a skipped element (such as ``</script>``) is now translated; it
  was skipped with the element.
- A dropdown's ``correct`` is no longer translated on its own. It is set to the
  translated option at the source answer's position, because capa needs an
  exact match and the LLM wrote the same word differently in the two places
  ("avril" in the options, "Avril" as the answer), so no choice was graded
  correct. If the translated options can't be read, their count changed, or two
  of them came out the same, the dropdown keeps its source options, as does a
  source dropdown whose own options repeat or don't include ``correct``. The
  validation pass is held to the same rules. Options are matched by position,
  so an LLM that reorders them would move the answer.
- For course XML/HTML files and course updates, the optional validation pass is
  kept only when it changes nothing but translatable text. Output that drops,
  moves or renames an element, changes which expected answers a text or
  attribute quotes (including their case), points a dropdown's ``correct`` at a
  different option (or at none), or edits grading code, untranslated attributes,
  skipped text, untranslated numbers or links, or text after a comment, is
  discarded. The translation benchmark applies the same check to its validator
  arms.
- The translation log row is written after the import succeeds, not before, so
  a row means a translated course, and its stats name the target course. A
  failed log write after the import only warns.

[0.12.4] - 2026-11-20
~~~~~~~~~~~~~~~~~~~~~
Changed
-------
- The benchmark run admin page leads with the verdict as a sentence, then a
  Final ranking table in the verdict's order and an Initial scoring table with
  one overall per judge, its criteria shown under it. Excluded judges show in
  the Summary section, run settings collapse, and the candidate list no longer
  repeats the scores.

[0.12.3] - 2026-11-02
~~~~~~~~~~~~~~~~~~~~~
Fixed
-----
- Benchmark tasks no longer name ``edx.cms.core.low``, which no deployed worker
  consumes, so runs sat queued forever. They now use the default queue.

[0.12.1] - 2026-10-09
~~~~~~~~~~~~~~~~~~~~~
Changed
-------
- ``litellm`` is pinned to 1.88.6 (from 1.83.0), which clears the published
  LiteLLM advisories. They all affect the LiteLLM Proxy server, which this
  plugin does not run; it only calls ``completion()`` in-process. 1.88.6
  requires ``aiohttp>=3.14.2`` and ``importlib-metadata<9``.

[0.12.0] - 2026-10-06
~~~~~~~~~~~~~~~~~~~~~
Changed
-------
- The benchmark is a course block, named by ``--benchmark-block <usage key>``,
  and the run records that key. The committed fixture is gone, so the package
  carries no course content and the licence question with it. The published
  revision is read, matching what a course export contains.
- Benchmark content is translated as HTML rather than XML. An html block's
  body is a fragment with no single root, and production already picks
  ``tag_handling`` from the file suffix, so the benchmark now measures the
  path production takes instead of an XML-mode approximation. The old
  fixture's ``<html>`` wrapper existed only to satisfy the XML parser. Only
  ``html`` blocks are accepted: a ``problem`` block has a body too, but it
  exports as ``.xml`` and production translates it as XML.
- Only validated pairings are candidates. The unvalidated arm is still
  translated, because every validator reads it, but it is deleted once they
  have and is never scored: a run now compares ``translators x translators``
  arms rather than ``translators x (translators + 1)``. The provider's own
  failure message is copied onto the dependent arms before the source row
  goes, so a failed translation still says why.
- The verdict always comes from the comparative pass. Mean rank from the
  scoring pass orders the standings and picks the shortlist, but the winner
  is the lowest mean comparative rank, declined only on a tie. The previous
  rule required both signals to agree and produced no winner whenever they
  did not.
- New ``--comparative-only`` flag skips the scoring pass and ranks every
  candidate in one call per judge, taking a run from
  ``candidates x judges + judges`` calls down to ``judges``. The standings
  then show mean comparative rank and no mean score. It refuses to start when
  the candidates outnumber the 26 anonymous labels one call can carry, since
  the label mapping would otherwise drop the excess silently. It also refuses
  a single translator, which leaves nothing to compare. If fewer than two
  candidates survive translation and validation, the run says so, rather than
  reporting that no judge ranked anything.
- ``TranslationBenchmarkScore`` allows null accuracy/fluency/terminology, for
  runs that never scored on the 1-10 scale.
- ``TranslationBenchmark`` records ``comparative_only``, so the console
  report states which passes ran instead of guessing from whether any row
  happened to carry a score. The admin still reads the rows, because it
  renders what a run produced rather than what it intended.
- Benchmark tasks read the block through a cache keyed on the run, which is
  also what they now carry instead of the block id. A 10-translator,
  4-judge run made roughly 500 modulestore reads of the same block, each
  decoding a whole course structure on the queue shared with course
  publishing; it is now about one per worker process per run. A republish
  mid-run no longer splits the arms a single worker produced, and a worker
  warm from an earlier run cannot serve that run's copy to a later one.
  Tasks also address rows scoped to their run, so a call carrying ids from
  another run resolves nothing rather than reading or overwriting a
  finished run's arms.
- An unreadable benchmark block stops a run that has nothing to report yet,
  rather than being recorded as each provider's failure. Once a run holds
  work worth printing it is recorded as that judge's exclusion instead,
  with the block named: the cache is per worker process per run, so one
  cold worker finding the block gone is not grounds to discard a scoring
  pass already paid for.
- Every path that ends a run records why its judges dropped out. The path
  that refuses a run because nothing was ranked never reached the usual
  writer, which was the one case the field had been added for.
- The subtitle system prompt lives on ``LLMProvider`` instead of being copied
  into all four providers. Mistral's extra rule is an override; the prompt each
  provider sends is unchanged, verified byte for byte against the copies.
- ``run_translation_benchmark`` dispatches its work as Celery tasks on the CMS
  workers instead of an in-process thread pool. A 10-translator, 4-judge run is
  ~550 calls, which one process serialises into hours; the CMS workers run many
  of them at once. Tasks go to ``edx.cms.core.low``, retry only on ``Timeout``
  and ``RateLimitError``, and each stage is awaited before the next begins.
- ``TranslationBenchmark`` records ``completed_at``. Arms are written as their
  tasks finish, so without it an interrupted run is indistinguishable from a
  finished one in the table it is meant to make comparable over time.
- ``TranslationBenchmarkCandidate`` keeps the content each arm was scored on, so
  tasks address rows by id rather than passing documents through the broker,
  and a stored verdict can be checked against the text behind it.

- Benchmark test coverage is driven by mutation testing rather than by
  reading the tests. The retry, queue and ``propagate=False`` assertions all
  passed while the mechanisms they name were disconnected; they now drive the
  code path instead. ``_dispatch``'s deadline and revoke, the per-judge
  shuffle, the shortlist cut, the majority denominator and the read-only admin
  were untested and are covered.

- The admin standings give each judge its own column — that judge's position,
  its raw accuracy/fluency/terminology, and its comparative rank — and print
  the verdict above the table. When the scoring pass ran, mean rank comes from
  it alone, so a candidate can lead the standings while both judges ranked it
  low head to head; the stored record showed only the flattering half. A
  ``--comparative-only`` run has no scores, so its columns carry ranks alone
  and the legend above the table says so.

Fixed
-----
- A rate limit or timeout in ``translate_course`` is retried instead of being
  hidden or failing the run at once. ``translate_text`` used to swallow it on
  HTML/XML, so the file stayed English and the course still imported, and the
  subtitle path reported it as "validation failed". ``translate_file_task``,
  ``translate_info_updates_task`` and ``translate_policy_json_task`` now let
  these errors reach their Celery retry (``TRANSLATE_FILE_TASK_LIMITS``); the
  last two had none before. If the retries run out, the file fails the run,
  the same as any other failed file. A throttled validation call is still
  skipped, keeping the unvalidated translation, as before.
  A rate-limited subtitle batch is no longer retried straight away at half
  size, which only sent more requests to a provider already throttling.
- Any other API error (an overloaded Anthropic model, a 500, a bad key) or the
  Celery soft time limit during HTML/XML translation now fails the file, and so
  the ``translate_course`` run, instead of shipping that page in English. That
  includes a content-filter rejection on one page, and a reply that is empty or
  only whitespace (a refusal or a length cut-off) on any path.
  ``translate_text`` used to return the English source, which the task wrote
  and reported as a success. The soft time limit also no longer starts another
  subtitle batch, since its name matched the ``"limit"`` keyword.
- A translator whose batch protocol broke is now reported as failed rather
  than scored as bad. ``translate_text`` keeps the original unit whenever a
  reply arrives without its ``:::N:::`` markers and then reserializes, so a
  wholly untranslated document differs from the source — a header comment
  outside the root is dropped, for one — and the byte comparison missed it.
  The gate compares units instead, requiring every unit to be unchanged so
  that units reading identically in any language do not fail a real
  translation.
- A judge reply whose trailing prose contains a brace ("hope that helps :}")
  is parsed instead of rejected. Slicing to the last ``}`` swallowed the prose
  after the object, and a rejected reply drops that judge from the whole
  scoring pass.
- Judging calls are bounded and no longer retried by the provider client.
  Scoring and ranking inherited the configured request timeout (300s for most
  providers) and the client's two retries, so one hang could hold a worker slot
  for 15 minutes. Scoring is now capped at 120s and ranking at 180s, both with
  retries off.
- Validation from the benchmark allows a single 240s attempt rather than three
  90s ones, so a slow-but-working model gets to finish instead of failing three
  times — and slightly under the old 270s worst case.
- Gemini now asks for ``temperature=1.0`` rather than 0.0. Gemini 3 accepts a
  lower value without error and then behaves badly on it — litellm warns it
  "can cause infinite loops, degraded reasoning performance, and failure on
  complex tasks", which showed up as whole-document validation calls hanging
  until they timed out while the smaller chunked translation calls succeeded.
- ``_call_llm`` no longer probes the same temperature twice when a provider
  already asks for the fallback value.

Added
-----
- ``run_translation_benchmark`` management command. Translates the chosen benchmark
  with every configured translator, reviews each translation with every
  validator, has every judge score the results, and reports which
  translator/validator pairing wins. Candidates are ordered by mean rank,
  which picks the shortlist for the comparative pass; that pass names the
  winner, by lowest mean comparative rank. Results are stored in
  ``TranslationBenchmark``, ``TranslationBenchmarkCandidate`` and
  ``TranslationBenchmarkScore``, and readable in the Django admin, where a run
  can be deleted but not edited. A judge dropped from the scoring pass is
  recorded on the run with the reason, so a stored run says why it rests on
  fewer judges rather than leaving it to be inferred from missing rows.
  English is refused as a target, since it is the source.
- The report counts translation units a provider handed back identical to the
  source, so a partially translated document can be recognised as such rather
  than read as the model's judgement. Diagnostic only: it is not part of the
  ranking.
- ``AnthropicProvider``, so Claude models can be used as translators,
  validators or judges. Configure an ``"anthropic"`` entry in
  ``TRANSLATIONS_PROVIDERS``.

- ``LLMProvider._call_llm`` can now send a request with no ``temperature`` at
  all. Models that removed the parameter rather than restricting its values
  (Claude Opus 5, Sonnet 5, Opus 4.8/4.7) rejected both the requested
  temperature and the 1.0 fallback, so every call to them failed. Whichever
  option a model accepts — including sending none — is memoized per (model,
  requested temperature), so the probing is paid once per process rather than
  on every request.

[0.11.0] - 2026-09-30
~~~~~~~~~~~~~~~~~~~~~
Added
-----
* ``azure`` translation provider for Azure OpenAI. It sends LiteLLM
  ``azure/<deployment>`` model names and authenticates with an Entra token from
  ``DefaultAzureCredential`` (workload identity in-cluster, ``az login``
  locally), never an API key.
* The flat ``AZURE_OPENAI_ENDPOINT``, ``AZURE_OPENAI_API_VERSION`` and
  ``AZURE_OPENAI_DEFAULT_DEPLOYMENT`` settings are folded into
  ``TRANSLATIONS_PROVIDERS["azure"]`` when ``AZURE_OPENAI_ENDPOINT`` is set.
  This happens in both the common and production settings hooks, because
  production YAML is loaded after the common hook runs.
