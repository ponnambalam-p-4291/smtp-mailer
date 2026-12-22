#!/usr/bin/env sh
# Compile and run SmtpMailer directly (no fat jar needed), reading config.properties
# and message.properties from this folder by default.
#
# Requires: a JDK (javac) 11+ and Maven (mvn). Maven is used only to fetch the Jakarta
# Mail jars into a cached classpath on the first run.
#
# Usage:
#   ./run.sh                       # uses config.properties + message.properties
#   ./run.sh --to a@b.com          # any flag overrides the properties files
#   ./run.sh --message other.properties
set -e
DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
cd "$DIR"

command -v javac >/dev/null 2>&1 || { echo "ERROR: javac (a JDK 11+, not just a JRE) is required on PATH." >&2; exit 1; }
command -v mvn   >/dev/null 2>&1 || { echo "ERROR: Maven (mvn) is required to fetch the Jakarta Mail jars." >&2; exit 1; }

CLASSES="target/classes"
CP="target/deps.cp"

# Resolve the dependency classpath once (cached). Delete target/deps.cp to refresh.
if [ ! -s "$CP" ]; then
  echo "Fetching dependencies via Maven (first run only)..."
  mkdir -p target
  mvn -q dependency:build-classpath -Dmdep.outputFile="$CP"
fi
DEPS="$(cat "$CP")"

# Compile sources.
mkdir -p "$CLASSES"
javac -cp "$DEPS" -d "$CLASSES" $(find src/main/java -name '*.java')

# Run the class. Extra args override values from the properties files.
exec java -cp "$CLASSES:$DEPS" com.zoho.mailtools.smtp.SmtpMailer "$@"
