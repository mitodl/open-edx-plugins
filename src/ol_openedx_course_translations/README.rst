OL Open edX Course Translations
===============================

An Open edX plugin to manage course translations.

Purpose
*******

Translate course content into multiple languages to enhance accessibility for a global audience.

Version Compatibility
======================

For this plugin's compatibility with Open edX, see the
`Open edX Release Compatibility table <../../docs#open-edx-release-compatibility>`_.

Setup
=====

For detailed installation instructions, please refer to the `plugin installation guide <../../docs#installation-guide>`_.

Installation required in:

* Studio (CMS)
* LMS

Configuration
=============

- Add the following configuration values to the config file in Open edX. For any release after Juniper, that config file is ``/edx/etc/lms.yml`` and ``/edx/etc/cms.yml``. If you're using ``private.py``, add these values to ``lms/envs/private.py`` and ``cms/envs/private.py``. These should be added to the top level. **Ask a fellow developer for these values.**

  .. code-block:: python

       # Output directory for translated courses
       # Default: /openedx/data/course_translations/
       COURSE_TRANSLATIONS_BASE_DIR: "/openedx/data/course_translations/"

       # Relative path (within exported course/course/) for course updates JSON
       # where each item's `content` HTML is translated.
       # Default: info/updates.items.json
       COURSE_TRANSLATIONS_UPDATES_ITEMS_JSON_RELATIVE_PATH: "info/updates.items.json"

       # Translation providers configuration
       TRANSLATIONS_PROVIDERS: {
           "default_provider": "mistral",  # Default provider to use
           "openai": {
               "api_key": "<YOUR_OPENAI_API_KEY>",
               "default_model": "gpt-5.2",
           },
           "gemini": {
               "api_key": "<YOUR_GEMINI_API_KEY>",
               "default_model": "gemini-3.1-pro-preview",
           },
           "mistral": {
               "api_key": "<YOUR_MISTRAL_API_KEY>",
               "default_model": "mistral-large-latest",
           },
       }
       LITE_LLM_REQUEST_TIMEOUT: 300  # Timeout for LLM API requests in seconds

- For Tutor installations, these values can also be managed through a `custom Tutor plugin <https://docs.tutor.edly.io/tutorials/plugin.html#plugin-development-tutorial>`_.

Translation Providers
=====================

The plugin supports multiple translation providers:

- OpenAI (GPT models)
- Azure OpenAI (GPT models, authenticated with Entra ID)
- Gemini (Google)
- Mistral
- Anthropic (Claude models)

**Configuration**

All providers are configured through the ``TRANSLATIONS_PROVIDERS`` dictionary in your settings:

.. code-block:: python

    TRANSLATIONS_PROVIDERS = {
        "default_provider": "mistral",  # Optional: default provider for commands
        "openai": {
            "api_key": "<YOUR_OPENAI_API_KEY>",
            "default_model": "gpt-5.2",  # Optional: used when model not specified
        },
        "gemini": {
            "api_key": "<YOUR_GEMINI_API_KEY>",
            "default_model": "gemini-3.1-pro-preview",
        },
        "mistral": {
            "api_key": "<YOUR_MISTRAL_API_KEY>",
            "default_model": "mistral-large-latest",
        },
        "anthropic": {
            "api_key": "<YOUR_ANTHROPIC_API_KEY>",
            "default_model": "claude-opus-5",
        },
    }

**Azure OpenAI**

The ``azure`` provider has no API key. It authenticates with an Entra ID token from
``azure.identity.DefaultAzureCredential``, which uses workload identity in Kubernetes
(the ``AZURE_CLIENT_ID``, ``AZURE_TENANT_ID`` and ``AZURE_FEDERATED_TOKEN_FILE``
environment variables) and the Azure CLI login (``az login``) on a laptop.

It is configured with flat settings rather than an entry in ``TRANSLATIONS_PROVIDERS``.
When ``AZURE_OPENAI_ENDPOINT`` is set, the plugin adds an ``azure`` entry to
``TRANSLATIONS_PROVIDERS`` from them and leaves the other providers as they are:

.. code-block:: yaml

    AZURE_OPENAI_ENDPOINT: "https://<account>.openai.azure.com/"
    AZURE_OPENAI_API_VERSION: "2024-10-21"
    AZURE_OPENAI_DEFAULT_DEPLOYMENT: "gpt-5.2"

The model part of an ``azure/<model>`` provider specification is the Azure deployment
name (e.g., ``azure/gpt-5-mini``).

**Important Notes:**

1. **Default Models**: The ``default_model`` in each provider's configuration is used when you specify a provider without a model (e.g., ``openai`` instead of ``openai/gpt-5.2``).

**Provider Selection**

You can specify providers in two ways:

1. **Provider only** (uses default model from settings):

.. code-block:: bash

    ./manage.py cms translate_course \
        --source-course-id course-v1:TestOrg+Source+Run \
        --target-course-id course-v1:TestOrg+Arabic+Run \
        --target-language ar \
        --content-translation-provider openai \
        --srt-translation-provider gemini

2. **Provider with specific model**:

.. code-block:: bash

    ./manage.py cms translate_course \
        --source-course-id course-v1:TestOrg+Source+Run \
        --target-course-id course-v1:TestOrg+Arabic+Run \
        --target-language ar \
        --content-translation-provider openai/gpt-5.2 \
        --srt-translation-provider gemini/gemini-3.1-pro-preview

**Note:** If you specify a provider without a model (e.g., ``openai`` instead of ``openai/gpt-5.2``), the system will use the ``default_model`` configured in ``TRANSLATIONS_PROVIDERS`` for that provider.

Translating a Course
====================

The command reads the source course directly from the modulestore, translates its
content, and imports the result into the target course. No manual export or TAR
file handling is required.

1. Open the CMS shell.
2. Run the management command:

   .. code-block:: bash

        ./manage.py cms translate_course \
            --source-course-id course-v1:TestOrg+Source+Run \
            --target-course-id course-v1:TestOrg+Arabic+Run \
            --source-language en \
            --target-language ar \
            --content-translation-provider openai \
            --srt-translation-provider gemini \
            --translation-validation-provider openai/gpt-5.2 \
            --content-glossary /path/to/content/glossary \
            --srt-glossary /path/to/srt/glossary

   The target course is created automatically if it does not already exist.

**Command Options:**

- ``--source-course-id``: Course key of the source course to translate (required). Example: ``course-v1:Org+Course+Run``
- ``--target-course-id``: Course key of the target course to import translated content into (required). The course is created automatically if it does not exist.
- ``--source-language``: Source language code (default: en)
- ``--target-language``: Target language code (required)
- ``--content-translation-provider``: Translation provider for content (XML/HTML and text) (required).

  Format:

  - ``PROVIDER`` - uses provider with default model from settings (e.g., ``openai``, ``gemini``, ``mistral``)
  - ``PROVIDER/MODEL`` - uses provider with specific model (e.g., ``openai/gpt-5.2``, ``gemini/gemini-3.1-pro-preview``, ``mistral/mistral-large-latest``)

- ``--srt-translation-provider``: Translation provider for SRT subtitles (required). Same format as ``--content-translation-provider``
- ``--translation-validation-provider``: Optional provider to validate/fix XML/HTML translations after translation.
- ``--content-glossary``: Path to glossary directory for content (XML/HTML and text) translation (optional)
- ``--srt-glossary``: Path to glossary directory for SRT subtitle translation (optional)
- ``--yes``: Skip the confirmation prompt, for runs with no one to answer it (optional).
- ``--batch-size``: Number of translation tasks to run concurrently per batch (optional, default: 20). SRT tasks are still forced to a batch size of 1 when using the Mistral provider, regardless of this setting.

The command also translates ``course/info/updates.items.json`` (or the path
configured in ``COURSE_TRANSLATIONS_UPDATES_ITEMS_JSON_RELATIVE_PATH``) by
translating each update item's ``content`` field as HTML.

**Examples:**

.. code-block:: bash

    # Use OpenAI and Gemini with default models from settings
    ./manage.py cms translate_course \
        --source-course-id course-v1:MyOrg+EnglishCourse+2024 \
        --target-course-id course-v1:MyOrg+FrenchCourse+2024 \
        --target-language fr \
        --content-translation-provider openai \
        --srt-translation-provider gemini

    # Use OpenAI with specific model for content, Gemini with default for subtitles
    ./manage.py cms translate_course \
        --source-course-id course-v1:MyOrg+EnglishCourse+2024 \
        --target-course-id course-v1:MyOrg+FrenchCourse+2024 \
        --target-language fr \
        --content-translation-provider openai/gpt-5.2 \
        --srt-translation-provider gemini

    # Use Mistral with specific model and separate glossaries for content and SRT
    ./manage.py cms translate_course \
        --source-course-id course-v1:MyOrg+EnglishCourse+2024 \
        --target-course-id course-v1:MyOrg+SpanishCourse+2024 \
        --target-language es \
        --content-translation-provider mistral/mistral-large-latest \
        --srt-translation-provider mistral/mistral-large-latest \
        --content-glossary /path/to/content/glossary \
        --srt-glossary /path/to/srt/glossary

    # Use different glossaries for content vs subtitles
    ./manage.py cms translate_course \
        --source-course-id course-v1:MyOrg+EnglishCourse+2024 \
        --target-course-id course-v1:MyOrg+SpanishCourse+2024 \
        --target-language es \
        --content-translation-provider openai \
        --srt-translation-provider gemini \
        --content-glossary /path/to/technical/glossary \
        --srt-glossary /path/to/conversational/glossary

**Glossary Support:**

You can use separate glossaries for content and subtitle translation. This allows you to apply different terminology choices based on context:

- **Content glossary** (``--content-glossary``): Used for XML/HTML content, policy files, ``info/updates.items.json`` HTML content, and text-based course materials. Typically contains more formal or technical terminology.
- **SRT glossary** (``--srt-glossary``): Used for subtitle translation. Can contain more conversational or context-specific terms appropriate for spoken content.

Create language-specific glossary files in each glossary directory:

.. code-block:: bash

    # Content glossary structure
    glossaries/technical/
    ├── ar.txt  # Arabic glossary
    ├── fr.txt  # French glossary
    └── es.txt  # Spanish glossary

    # SRT glossary structure
    glossaries/conversational/
    ├── ar.txt  # Arabic glossary
    ├── fr.txt  # French glossary
    └── es.txt  # Spanish glossary

Format: One term per line as "source_term : translated_term"

.. code-block:: text

    # es HINTS
    ## TERM MAPPINGS
    These are preferred terminology choices for this language. Use them whenever they sound natural; adapt freely if context requires.

    - 'accuracy' : 'exactitud'
    - 'activation function' : 'función de activación'
    - 'artificial intelligence' : 'inteligencia artificial'
    - 'AUC' : 'AUC'

**Note:** Both glossary arguments are optional. If not provided, translation will proceed without glossary terms. You can provide one, both, or neither glossary as needed.

Subtitle Translation and Validation
====================================

The course translation system includes robust subtitle (SRT) translation with automatic validation and retry mechanisms to ensure high-quality translations with preserved timing information.

**Translation Process**

The subtitle translation follows a multi-stage process with built-in quality checks:

1. **Initial Translation**: Subtitles are translated using your configured provider
2. **Validation**: Timestamps, subtitle count, and content are validated to ensure integrity
3. **Automatic Retry**: If validation fails, the system automatically retries translation (up to 1 additional attempt)
4. **Task Failure**: If all retries fail validation, the translation task fails to prevent corrupted subtitle files

**Validation Rules**

The system validates subtitle translations against these criteria:

- **Subtitle Count**: Translated file must have the same number of subtitle blocks as the original
- **Index Matching**: Each subtitle block index must match the original (e.g., if original has blocks 1-100, translation must have blocks 1-100 in the same order)
- **Timestamp Preservation**: Start and end times for each subtitle block must remain unchanged
- **Content Validation**: Non-empty original subtitles must have non-empty translations (blank translations are flagged as errors)

**Example Validation Process:**

.. code-block:: text

    1. Initial Translation (using OpenAI):
       ✓ 150 subtitle blocks translated
       ✗ Validation failed: 3 blocks have mismatched timestamps

    2. Retry Attempt:
       ✓ 150 subtitle blocks translated
       ✗ Validation failed: 2 blocks still have issues

    3. Task Failure:
       ❌ Translation failed after all retries
       ❌ Task aborted to prevent corrupted subtitle files

**Failure Handling**

If subtitle translation fails after all attempts:

- The translation task will fail with a ``ValueError``
- The entire course translation will be aborted to prevent incomplete translations
- The translated course directory will be automatically cleaned up
- An error message will indicate which subtitle file caused the failure
- No partial or corrupted translation files will be left behind

**Sentence-level subtitles**

By default (``COURSE_TRANSLATIONS_SENTENCE_LEVEL_SUBTITLES = True``) each
sentence is translated as a whole, with the word order of the target language,
and then split back over the same cues. Batches are cut at sentence ends, and a
retry never halves a batch below 10 cues. Set the setting to ``False`` to go
back to translating each cue on its own.

Re-translating only the subtitles of an existing run, with no export or
import, writes the new transcripts straight to VAL. VAL transcripts belong to
the video, not the run, so the source run's videos also gain the new language
(a full translation does the same); the MITx Online theme hides the player's
transcript-language menu:

.. code-block:: bash

    ./manage.py cms translate_course \
        --source-course-id course-v1:MITx+T1+2026 \
        --target-course-id course-v1:MITx+T1+2026_zh \
        --target-language zh_HANS --only subtitles --yes

``--only content`` translates everything except the subtitles.

AI Dubbing
==========

A translated run plays the English audio of its videos. Dubbing makes a copy of
each video with speech generated from the run's translated subtitles, and swaps
the copies into the run.

**How it works**

1. ``dub_course_videos`` (or the "Dub and swap the target run's videos" admin
   action on a translation log) queues one task per video on the
   ``COURSE_DUBBING["queue"]`` Celery queue. It refuses to queue anything while
   ``storage_bucket``, ``mediaconvert_queue_arn``, ``mediaconvert_role_arn`` or
   ``COURSE_DUBBING_OPENROUTER_API_KEY`` is unset.
2. The task reads the video's transcript in the run's language from VAL, groups
   the cues into sentences, speaks each sentence with OpenRouter TTS (ElevenLabs
   v4 Turbo by default), stretches each clip (0.8-1.3x, up to 1.6x when a
   video needs it) toward the time its
   English cues took without overlapping the one before, and builds one audio
   track the length of the video. If the voice is gone, the whole video is
   spoken with the fallback voice.
3. It uploads the track to S3 and submits an AWS MediaConvert job that reads the
   video's original upload from OVS CloudFront over HTTPS (or the
   ``desktop_mp4`` URL when there is none; no OVS bucket access is needed) and
   replaces its audio with the track. The outputs
   copy the OVS ladder: HLS at 2M/1.5M/400k plus a 720p mp4.
4. A polling task waits for the job (``ListJobs`` on the dubbing MediaConvert queue, so IAM
   can limit polling to that queue), then registers the dub as a new VAL video
   (``DubbedVideo`` records which video it dubs) with retimed subtitles. A
   re-dub's previous version is deleted a day later, so viewers mid-playback
   are not cut off.
5. Once none of the run's dubs is pending, speaking or transcoding, its video
   blocks are swapped to their ready dubs. A task re-checks every
   ``poll_seconds``; if no dub finishes for about two days (at the default
   ``poll_seconds``) it swaps the ready ones and logs the stuck ones, which
   need ``--force``. A video whose
   dub failed keeps the English video, or its previous dub if this was a
   re-dub. Re-running dubbing on an undone run swaps it again. Pass
   ``--no-swap`` (to ``dub_course_videos`` or ``translate_course --dub``) to
   check the dubs first and swap later with ``swap_dubbed_videos``. It leaves
   dubs that are already live alone (a re-dub would go live in every run
   playing them). It doesn't cancel an auto-swap queued by an earlier run;
   undo that with ``swap_dubbed_videos --undo`` once it has swapped.
   ``swap_dubbed_videos`` (or its admin action) does the same swap by hand. It
   saves each block's old settings so ``--undo`` restores them, and turns on
   HLS for the run when HLS is enabled site-wide; ``--undo`` leaves HLS on (the
   English OVS videos have HLS too). Re-running ``translate_course`` re-imports
   the English videos, so a run that is swapped has its swap redone after the
   import. The import leaves a run that was never swapped, or was undone,
   alone.

One dub serves every run that uses the same source video. A dub made from an
older translation is reported as stale and re-dubbed with ``--force``. A
forced dub of a video whose job is still running is re-dubbed once that job
publishes, if the transcript changed meanwhile.

.. code-block:: bash

    ./manage.py cms dub_course_videos course-v1:MITx+T1+2026_zh  # swaps when done
    ./manage.py cms swap_dubbed_videos course-v1:MITx+T1+2026_zh --dry-run
    ./manage.py cms swap_dubbed_videos course-v1:MITx+T1+2026_zh
    ./manage.py cms swap_dubbed_videos course-v1:MITx+T1+2026_zh --undo

``translate_course --dub`` queues dubbing (and the swap) right after a
translation, and checks the dubbing settings before translating. The admin
pages for this plugin are only registered in Studio's admin.

**Configuration**

Workers need ``ffmpeg`` and AWS credentials allowed to use MediaConvert and the
storage bucket. ``COURSE_DUBBING`` keys left out fall back to the defaults in
``dubbing/conf.py``:

.. code-block:: yaml

    COURSE_DUBBING:
      queue: edx.cms.core.dubbing
      poll_queue: edx.cms.core.default  # short poll and cleanup tasks
      storage_bucket: mitxonline-production-edxapp-storage
      storage_prefix: media/dubbed-videos
      public_base_url: https://courses.mitxonline.mit.edu
      mediaconvert_region: us-east-1
      mediaconvert_queue_arn: arn:aws:mediaconvert:...
      mediaconvert_role_arn: arn:aws:iam::...
      voices:
        zh-Hans: DowyQ68vDpgFYdWVGjc3
    COURSE_DUBBING_OPENROUTER_API_KEY: <secret>

Benchmarking Translation Quality
================================

``run_translation_benchmark`` answers "which provider should translate this
language, and is it worth running a validator over the result?" with evidence
rather than opinion. It translates a chosen benchmark with every
translator, edits each translation with every validator, has every judge score
the results, and reports a winner.

.. code-block:: bash

    ./manage.py cms run_translation_benchmark \
        --benchmark-block block-v1:Org+Course+Run+type@html+block@abc123 \
        --target-language hi \
        --translators "openai/gpt-5.2,gemini/gemini-3.1-pro-preview,mistral/mistral-large-latest" \
        --judges "openai/gpt-5.2,anthropic/claude-opus-5"

**Arguments**

- ``--benchmark-block`` (required): usage key of the course block to translate.
  Its published body is the benchmark; nothing ships with the plugin.
- ``--target-language`` (required): must be in ``COURSE_TRANSLATIONS_SUPPORTED_LANGUAGES``
  and not ``en``, the source language.
- ``--translators``: comma-separated ``PROVIDER`` or ``PROVIDER/MODEL`` specs. The same
  roster is used as the validator set, so a run covers every translator/validator
  pairing — ``translators x translators`` candidates. Defaults to every provider
  with an ``api_key``, plus ``azure`` when configured.
- ``--judges``: comma-separated specs that score the candidates. Defaults to every
  provider with an ``api_key``, plus ``azure`` when configured. A provider may be
  a translator and a judge at once.
- ``--comparative-only``: skip the scoring pass and rank every candidate in one
  call per judge. Turns ``candidates x judges + judges`` judging calls into
  ``judges``, at the cost of the absolute scores, the mean-score column and the
  shortlist. Refuses to run above 26 candidates, the number of anonymous labels
  one comparative call can carry.
- ``--yes``: skip the run-size confirmation.

A roster entry whose provider has no ``api_key`` is skipped with a note rather than
failing the run (``azure`` needs none: it authenticates with Entra ID), so a
partly configured environment still produces a comparison.
A provider named on the command line but absent from ``TRANSLATIONS_PROVIDERS`` is
fatal instead — skipping it would answer a different question than the one asked.

The work runs as Celery tasks on the CMS workers, so a large run is not bound
by one process. Each stage is dispatched as a group and awaited before the next
begins; the command prints progress and must stay open for the duration. Tasks
use the default Celery queue, which the CMS workers share with course
publishing — schedule large runs accordingly.

**What a run does**

1. Translates the benchmark once per translator, reusing that translation across
   all of its validator arms so the arms differ only by validator. The
   unvalidated translation is scaffolding: every validator reads it, then it is
   deleted, so only validated pairings are scored.
2. Runs each validator over each translation. A validator whose output is no
   longer markup is reported and its arm dropped, never scored.
3. Has every judge score every surviving candidate on accuracy, fluency and terminology
   from 1 to 10, one candidate per call.
4. Orders candidates by **mean rank**: each judge's own scores are sorted into
   positions, and those positions are averaged. This gives every judge one equal
   vote regardless of how wide a range it uses. A judge whose reply cannot be
   parsed is dropped from the whole scoring pass, so every candidate is ranked
   over the same set of judges.
5. Sends the leaders — the top five plus anything tied with fifth, capped at
   eight — to a second pass where each judge ranks them side by side,
   anonymized and shuffled per judge. A judge that fails here keeps its scores
   and drops out of the verdict only. With ``--comparative-only`` this is the
   first and only judging pass, and every candidate goes into it.
6. Names the candidate with the lowest mean comparative rank. The verdict
   always comes from the comparative pass — mean rank from the scoring pass
   orders the table and chooses the shortlist, but does not decide the winner.
   A tie at the top is the only refusal, because one pass has no second signal
   to break it.

``--comparative-only`` skips steps 3 and 4 entirely and ranks every candidate
in a single call per judge. That trades ``candidates x judges`` scoring calls
for nothing, at the cost of the absolute scores, the mean-score column and the
shortlist. It refuses to run when the candidates outnumber the 26 anonymous
labels a single comparative call can carry.

**Reading the output**

The table lists every scored candidate with its mean rank, mean score, ``spread``
(the gap between its best and worst position across judges), the number of judges
behind it, and the ``unchanged`` count below. A large spread
means the judges disagreed about that candidate, and is worth more attention
than a small difference in mean rank.

The ``unchanged`` column counts translation units the provider returned identical
to the source. It is a diagnostic, not part of the ranking: some units are
identical in any language, but a high count means the provider skipped content
and the score belongs to a partial translation. In ``--comparative-only`` runs
there is no mean score and the column reads ``—``; ``mean rank`` is then the
mean comparative rank. Arms that failed — a translation
whose every unit came back unchanged, or a validator that returned prose or restructured the
markup — are listed under the table with the reason, so a short table is never a
silent one.

Results are stored in ``TranslationBenchmark``, ``TranslationBenchmarkCandidate``
and ``TranslationBenchmarkScore``, and shown in the Django admin. A run can't be
edited there, only deleted as a whole. The run page leads with the winner in a
sentence, then two tables:

- **Final ranking**: the comparative pass, in the verdict's order, so row 1 is
  the winner unless the top place is tied, which names no winner. It shows each
  candidate's average place and the place each judge gave.
- **Initial scoring**: every scored candidate's 1-10 overall from each judge
  (with accuracy/fluency/terminology under it), its average place across judges,
  which picked the shortlist, and whether it was ranked side by side.
  A ``--comparative-only`` run scored nothing, so this table is not shown.

Each table is shown when the run's stored rows hold that pass, whatever the run
was flagged as. The candidate list below them names every pairing and why any
was excluded. Each candidate row keeps the content it was scored on in the
database — not shown in the admin — so a verdict can be checked against the
text the judges actually saw.

A judge dropped
from the scoring pass is recorded on the run in ``excluded_judges`` together
with the reason, so a run that rests on fewer judges says so months later.

**The benchmark content**

Nothing is bundled. Point the command at an ``html`` course block and its
published body becomes the benchmark::

    --benchmark-block block-v1:Org+Course+Run+type@html+block@abc123

The published revision is read, not the Studio draft: it is what a course
export contains, so the benchmark measures the same text ``translate_course``
would process, and it does not shift under an author editing in Studio. The
command re-reads the block after creating the run row, so the unchanged-unit
diagnostic is measured against the run's own copy rather than the one the
size estimate was built from.

Each worker process reads the block once per run and reuses it for every task
it runs, which keeps a run from re-reading the course structure hundreds of
times and pins the text that worker measures. The cache key is the run,
which records the block, so a later run never inherits an earlier one's copy. What it does not promise:
workers take their first task at different moments, so a republish *during* a
run still reaches whichever of them has not read yet, and a worker juggling
more runs than it caches re-reads the block for one it evicted.

An html block's body is a fragment with no single root, so it is translated as
HTML — the same ``tag_handling`` production picks from a ``.html`` file
suffix. Only ``html`` blocks are accepted for that reason: a ``problem`` block
has a body too, but it exports as ``.xml``. A block of the wrong type, one
with no markup body, or one whose body has no translatable text, is reported
before anything is spent.

Because the block is live content, two runs naming the same block are only
comparable if nobody republished it in between. The run records the usage key,
not a copy of the text.

The methodology, and the alternatives that were rejected, are recorded in
``docs/adr/0001-translation-quality-benchmark-methodology.md``.

License
*******

The code in this repository is licensed under the AGPL 3.0 unless
otherwise noted.

Please see `LICENSE.txt <LICENSE.txt>`_ for details.
