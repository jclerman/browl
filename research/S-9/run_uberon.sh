#!/bin/bash
# Uberon: one run per reasoner, 30-min timeout. HermiT gets -Xmx5g in the 6 GB container.
D=$(cd "$(dirname "$0")" && pwd)
TMO=1800 "$D/bench.sh" sab-uberon -- /bin2/sabrina-query --classify /data2/uberon.ofn --workers 8 --trace
for s in hermit-individual-reuse hermit-creation-order; do
  TMO=1800 "$D/bench.sh" "$s-uberon" -- java -Xmx5g -XX:+ExitOnOutOfMemoryError -jar /robot.jar -vv reason \
    --input /data2/uberon.owl --reasoner $s --axiom-generators "SubClass EquivalentClass ClassAssertion" \
    --output "/out/$s-uberon.ttl"
done
