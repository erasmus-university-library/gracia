#!/usr/bin/env bash
# A repository `test` (admin / sekretsekret) with dummy schema.org content to try the files on:
# PERSONS persons (rec:person:<n>), 5 organizations and WORKS works (rec:work:<n>) that point at
# their authors and their publisher by their resource uris (ark:/99999/ir/<type>/<n>), and that
# have a file each: a dummy pdf of PDF_KB kilobytes, work-<n>.pdf (its content is the work's
# own: the hashes differ).
#
#   scripts/populate_schemaorg_with_files.sh [WORKS=100] [PERSONS=1000] [PDF_KB=32]
#
# Every file is a gracia:File of its work (name, hash, size, format, state). The bytes of the files are written
# to the staging directory (gracia.staging_dir of config.ini, or $GRACIA_STAGING_DIR), where the
# change events worker finds them: with `gracia serve` (the worker) running, they are put in the
# OCFL tar of each work (gracia.storage_dir), and can be downloaded at .../work/<n>/files/work-<n>.pdf.
# The staging directory is not emptied: what is left of an earlier run is the work of the cleanup.
#
# Run again, it starts over: `test` is dropped first (its schema, its row in `main`, storage/test).
# Needs `gracia serve-db` running and the venv active; run it where config.ini is. To measure
# what the files cost: `python bench/crud_bench.py --preset schemaorg_files --size 1100`.
set -euo pipefail

WORKS=${1:-100}
PERSONS=${2:-1000}
PDF_KB=${3:-32}
CONFIG=${GRACIA_CONFIG:-config.ini}
TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT

# where the files wait for the worker: the setting, relative to the file that has it
STAGING=${GRACIA_STAGING_DIR:-}
if [ -z "$STAGING" ] && [ -f "$CONFIG" ]; then
  STAGING=$(awk -F= '$1 ~ /^[[:space:]]*gracia\.staging_dir[[:space:]]*$/ {
      gsub(/^[[:space:]]+|[[:space:]]+$/, "", $2); print $2 }' "$CONFIG")
fi
STAGING=${STAGING:-data/tmp/staging}
case "$STAGING" in
  /*) ;;
  *) STAGING="$(dirname "$CONFIG")/$STAGING" ;;
esac
mkdir -p "$STAGING"

# the files: a dummy pdf for each work, in the staging directory under its SHA-512 (the way an
# upload leaves it: <staging>/<sha512>/<name>); work, hash and size in files.tsv
echo "making $WORKS files of $PDF_KB kB in $STAGING"
for n in $(seq 1 "$WORKS"); do
  pdf="$TMP/work-$n.pdf"
  awk -v n="$n" -v kb="$PDF_KB" 'BEGIN {
    srand(n); print "%PDF-1.4"; size = 9
    while (size < kb * 1024) {
      line = sprintf("%% work %d %09d", n, int(rand() * 1000000000)); print line; size += length(line) + 1
    }
    print "%%EOF"
  }' > "$pdf"
  hash=$(sha512sum "$pdf" | cut -d' ' -f1)
  size=$(wc -c < "$pdf")
  mkdir -p "$STAGING/$hash"
  mv "$pdf" "$STAGING/$hash/work-$n.pdf"
  printf '%s\t%s\t%s\n' "$n" "$hash" "$size"
done > "$TMP/files.tsv"

# start clean: drop the schema and its row in `main`, and the OCFL tars in storage/test
gracia repo drop test

(umask 077; echo sekretsekret > "$TMP/password")
gracia repo create test --preset schemaorg --admin admin --admin-password-file "$TMP/password"
awk -v persons="$PERSONS" -v works="$WORKS" '
function pick(list, size) { return list[int(rand() * size) + 1] }
function ark(type, number) { return "<ark:/99999/ir/" type "/" number ">" }
function node(type, number) {
  printf "<rec:%s:%d> a gracia:Record ;\n  gracia:resource_uri %s ;\n", type, number, ark(type, number)
}
{ hash[$1] = $2; size[$1] = $3 }   # files.tsv: work, hash, size
END {
  split("Ada Alan Grace Linus Margaret Dennis Barbara Ken Edsger Donald Frances Tim Radia Guido Hedy Bjarne Sophie Brian Katherine Niklaus", g, " ")
  split("Lovelace Turing Hopper Torvalds Hamilton Ritchie Liskov Thompson Dijkstra Knuth Allen Berners-Lee Perlman van-Rossum Lamarr Stroustrup Wilson Kernighan Johnson Wirth", f, " ")
  split("University Institute Library Academy Press Foundation", kind, " ")
  split("Amsterdam Delft Leiden Utrecht Groningen Rotterdam Eindhoven Maastricht Tilburg Wageningen", city, " ")
  split("Algorithms Compilers Databases Networks Graphics Security Languages Logic Systems Robotics", topic, " ")
  split("Early Modern Applied Formal Practical Concise Open Distributed Annotated Complete", adjective, " ")
  split("Computation Notation Reasoning Memory Search Types Proofs Machines Patterns Data", noun, " ")
  print "@prefix gracia: <https://gracia.pub/ns/> ."
  print "@prefix schema: <https://schema.org/> ."
  print "@prefix xsd: <http://www.w3.org/2001/XMLSchema#> ."
  srand(42)
  orgs = 5

  for (i = 1; i <= persons; i++) {
    a = pick(g, 20); b = pick(f, 20)
    node("person", i)
    printf "  gracia:resource [ a schema:Person ; schema:name \"%s %s\" ; schema:givenName \"%s\" ; schema:familyName \"%s\" ; schema:alternateName \"%s%d\" ] .\n", a, b, a, b, tolower(substr(a, 1, 1) b), i
  }

  for (i = 1; i <= orgs; i++) {
    name = pick(kind, 6) " of " pick(city, 10)
    node("organization", i)
    printf "  gracia:resource [ a schema:Organization ; schema:name \"%s\" ; schema:legalName \"Stichting %s %d\" ; schema:url <https://organization%d.example.org/> ; schema:description \"A dummy organization.\" ] .\n", name, name, i, i
  }

  for (i = 1; i <= works; i++) {
    second = (i % 3 == 0) ? " " ark("person", int(rand() * persons) + 1) : ""
    node("work", i)
    printf "  gracia:resource [ a schema:ScholarlyArticle ; schema:name \"%s %s of %s %d\" ; schema:author ( %s%s )", pick(adjective, 10), pick(noun, 10), pick(topic, 10), i, ark("person", int(rand() * persons) + 1), second
    printf " ; schema:abstract \"We study %s %s of %s.\" ; schema:datePublished \"%04d-%02d-%02d\"^^xsd:date ; schema:inLanguage \"en\" ; schema:publisher %s ] ;\n", tolower(pick(adjective, 10)), tolower(pick(noun, 10)), tolower(pick(topic, 10)), 1950 + int(rand() * 76), 1 + int(rand() * 12), 1 + int(rand() * 28), ark("organization", int(rand() * orgs) + 1)
    printf "  gracia:hasFile [ a gracia:File ; gracia:fileName \"work-%d.pdf\" ; gracia:state \"Public\" ; gracia:fileHash \"sha512:%s\" ; gracia:fileByteSize \"%d\"^^xsd:integer ; gracia:fileFormat \"application/pdf\" ] .\n", i, hash[i], size[i]
  }
}' "$TMP/files.tsv" > "$TMP/content.ttl"

time gracia -r test import "$TMP/content.ttl"
