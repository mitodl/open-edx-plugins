#!/bin/bash
set -e

# Default values
PLUGIN_NAME=""
MOUNT_DIR=""
SKIP_BUILD=false
SHARD=""

# Parse named arguments
while [[ $# -gt 0 ]]; do
	key="$1"
	case $key in
	--plugin)
		PLUGIN_NAME="$2"
		shift # past argument
		shift # past value
		;;
	--mount-dir)
		MOUNT_DIR="$2"
		shift
		shift
		;;
	--shard)
		SHARD="${2:-}"
		if [ -z "$SHARD" ]; then
			echo "Error: --shard requires a value of the form <index>/<count>"
			exit 1
		fi
		shift
		shift
		;;
	--skip-build)
		SKIP_BUILD=true
		shift
		# Check if the next argument looks like a value (not a flag)
		if [[ "$1" != "" && "$1" != --* ]]; then
			echo "Error: --skip-build does not take a value (did you mean just --skip-build?)"
			exit 1
		fi
		;;
	*) # unknown option
		echo "Unknown option $1"
		exit 1
		;;
	esac
done

if [ -n "$SHARD" ] && ! { [[ $SHARD =~ ^(0|[1-9][0-9]*)/[1-9][0-9]*$ ]] && ((${SHARD%/*} < ${SHARD#*/})); }; then
	echo "Error: --shard must be <index>/<count> with 0 <= index < count, got '$SHARD'"
	exit 1
fi

if [ -n "$SHARD" ] && [ -n "$PLUGIN_NAME" ]; then
	echo "Error: --shard cannot be combined with --plugin"
	exit 1
fi

echo "Running edx integration tests with the following parameters:"

if [ -n "$PLUGIN_NAME" ]; then
	echo "PLUGIN_NAME: $PLUGIN_NAME"
else
	echo "PLUGIN_NAME: (Running tests for ALL plugins)"
fi

# Remove trailing slash if present (but not if it's just "/")
if [ -n "$MOUNT_DIR" ] && [ "$MOUNT_DIR" != "/" ]; then
	MOUNT_DIR="${MOUNT_DIR%/}"
fi

if [ -n "$MOUNT_DIR" ]; then
	echo "MOUNT_DIR: $MOUNT_DIR"
else
	echo "MOUNT_DIR: (Using current working directory: $(pwd))"
fi
echo "=========================================="

source /openedx/venv/bin/activate
ls
pwd

mkdir -p reports

echo "===== Installing uv ====="
pip install uv

# Inert under GitHub Actions: the workflow reaches this script through
# `docker compose run`, which does not forward the runner's CI variable into
# the container, so this branch is never taken there. It is kept for anyone
# invoking the script by hand with CI set, and it only makes sense from
# /openedx/edx-platform, the container's working directory, where these
# relative paths resolve. Enabling it in CI would mean passing `-e CI` in
# ci.yml, which the openedx-dev image and the workflow's egg-info step
# already make unnecessary.
if [ $CI ]; then
	pip install -r ./requirements/edx/testing.txt

	# Installing edx-platform
	pip install -e .
fi

echo "Copying static files in edx-platform test_root if it doesn't exist"

cp -r /openedx/staticfiles /openedx/edx-platform/test_root/staticfiles

if [ -n "$MOUNT_DIR" ]; then
	echo "Switching to mount directory: $MOUNT_DIR"
	cd "$MOUNT_DIR" || {
		echo "Failed to cd into $MOUNT_DIR"
		exit 1
	}
fi

if [ "$SKIP_BUILD" != true ]; then
	# Installing test dependencies (this includes pytest-mock, responses, codecov, etc.)
	echo "===== Installing Packages ====="
	uv export --only-dev --no-hashes --no-annotate >ol_test_requirements.txt
	uv pip install -r ol_test_requirements.txt

	# The image's openedx_platform dist-info was built from an older checkout,
	# so its XBlock entry points can name modules master has since deleted.
	echo "===== Refreshing edx-platform metadata ====="
	uv pip install --no-deps -e /openedx/edx-platform

	# output the packages which are installed for logging
	echo "===== Installed Python Packages ====="
	pip freeze | sort
	echo "====================================="
else
	echo "Skipping build and package installation as --skip-build is enabled."
fi

# Plugins that may affect the tests of other plugins.
# e.g. openedx-companion-auth adds a redirect to the authentication
# that fails the authentication process for other plugins.
# ol-openedx-otel-monitoring instruments Django and sets global OTel providers.
isolated_plugins=("openedx-companion-auth" "ol-openedx-otel-monitoring")
export EDXAPP_TEST_MONGO_HOST=mongodb

# Function to run tests for a plugin
run_plugin_tests() {

	local plugin_dir="$1"
	local tests_directory="$plugin_dir/tests"

	# Check if tests directory exists
	if [ ! -d "$tests_directory" ]; then
		return 0
	fi

	# Installing the plugin
	plugin_name=$(basename "$plugin_dir" | sed 's/src\///' | sed 's/_/-/g')

	# Check if we have a built wheel/tarball for the plugin
	# Try both underscore and hyphen versions of the name
	plugin_name_underscore=$(basename "$plugin_dir" | sed 's/src\///')

	tarball=""
	# Look for wheel first, then tarball
	for ext in "whl" "tar.gz"; do
		for name_variant in "$plugin_name" "$plugin_name_underscore"; do
			found_file=$(ls dist 2>/dev/null | grep -E "^${name_variant}-.*\.${ext}$" | head -n 1)
			if [ -n "$found_file" ]; then
				tarball="$found_file"
				break 2
			fi
		done
	done

	if [ -n "$tarball" ]; then
		echo "Installing $plugin_name from dist/$tarball"
		uv pip install "dist/$tarball"
	else
		echo "No built package found for $plugin_name, installing in development mode"
		uv pip install -e "$plugin_dir"
	fi

	# Copying test_root only if it doesn't exist

	if [ -n "$MOUNT_DIR" ]; then
		DEST="$MOUNT_DIR/$plugin_dir/test_root"
	else
		DEST="$plugin_dir/test_root"
	fi

	if [ ! -d "$DEST" ]; then
		echo "Copying test_root to $DEST"
		cp -r /openedx/edx-platform/test_root/ "$DEST"
	else
		echo "test_root already exists at $DEST, skipping copy."
	fi
	echo "==============Running $plugin_dir tests=================="
	cd "$plugin_dir"

	# Run this plugin with CMS settings only.
	if [[ "$plugin_dir" == *"ol_openedx_uai_content_customization"* ]]; then
		echo "Using CMS settings only for $plugin_dir (skipping LMS run)."
		pytest_command="pytest . --cov . --ds=cms.envs.test"
	elif [[ "$plugin_dir" == *"ol_openedx_git_auto_export"* || "$plugin_dir" == *"ol_openedx_course_export"* || "$plugin_dir" == *"ol_openedx_video_thumbnail_copy"* ]]; then
		# CMS-only plugins (cms.djangoapp entry point, no lms.djangoapp). Under
		# LMS settings its app isn't installed at all, so its models/tasks fail
		# to import. --nomigrations matches edx-platform's own test convention,
		# which isn't inherited when pytest runs from inside a plugin directory
		# with its own pyproject.toml as the rootdir config.
		echo "Using CMS settings only for $plugin_dir (skipping LMS run)."
		pytest_command="pytest . --cov . --ds=cms.envs.test --nomigrations"
	# Check for the existence of settings/test.py
	elif [ -f "settings/test.py" ]; then
		pytest_command="pytest . --cov . --ds=settings.test"
	else
		# Check for a standalone settings module inside the package directory.
		# A standalone settings file is identified by the presence of INSTALLED_APPS
		# (as opposed to plugin_settings()-style files that delegate to the LMS).
		pkg_name=$(basename "$plugin_dir")
		if [ -f "${pkg_name}/settings/test.py" ] && grep -q "INSTALLED_APPS" "${pkg_name}/settings/test.py"; then
			pytest_command="pytest . --cov . --ds=${pkg_name}.settings.test"
		else
			pytest_command="pytest . --cov . --ds=lms.envs.test"
		fi
	fi

	# Run the pytest command
	$pytest_command
	local PYTEST_SUCCESS=$?
	# Exit code 5 is pytest's own "no tests collected" -- benign for a
	# plugin with no tests matching this settings module. Any other
	# nonzero status, including a collection error, fails the build.
	if [[ $PYTEST_SUCCESS -eq 5 ]]; then
		echo "No tests found."
		PYTEST_SUCCESS=0
	fi

	if [[ $PYTEST_SUCCESS -ne 0 ]]; then
		echo "pytest exited with a non-zero status"
		exit $PYTEST_SUCCESS
	fi

	# Run the pytest command with CMS settings (for plugins that have CMS tests)
	if [[ "$plugin_dir" == *"ol_openedx_chat"* || "$plugin_dir" == *"ol_openedx_course_sync"* || "$plugin_dir" == *"ol_openedx_canvas_integration"* ]]; then
		pytest . --cov . --ds=cms.envs.test

		PYTEST_SUCCESS=$?
		if [[ $PYTEST_SUCCESS -ne 0 ]]; then
			echo "pytest exited with a non-zero status"
			exit $PYTEST_SUCCESS
		fi
	fi

	coverage xml

	# Check if the plugin name is in the isolated_plugins list and uninstall it
	for plugin in "${isolated_plugins[@]}"; do
		if [[ "$plugin_name" == "$plugin" ]]; then
			pip uninstall -y "$plugin_name"
			break
		fi
	done
	cd ../..
}

# Check if a specific plugin name was provided
plugin="$PLUGIN_NAME"

set +e
if [ -n "$plugin" ]; then
	# Run tests only for the specified plugin
	plugin_dir="src/$plugin"
	if [ -d "$plugin_dir" ]; then
		echo "Running tests for specified plugin: $plugin"
		run_plugin_tests "$plugin_dir"
	else
		echo "Error: Plugin directory '$plugin_dir' not found."
		exit 1
	fi
else
	# Run tests for all plugins
	echo "Running tests for all plugins${SHARD:+ (shard $SHARD)}"
	# --shard I/N runs every Nth plugin with tests, starting at index I.
	# shortcut: round-robin, not timing-based; rebalance if one shard grows much slower.
	shard_index="${SHARD%/*}"
	shard_count="${SHARD#*/}"
	i=0
	for subdir in "src"/*; do
		if [ -d "$subdir/tests" ]; then
			if [ -z "$SHARD" ] || ((i % shard_count == shard_index)); then
				run_plugin_tests "$subdir"
			fi
			i=$((i + 1))
		fi
	done
fi
set -e
