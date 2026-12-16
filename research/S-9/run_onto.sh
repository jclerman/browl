#!/bin/bash
# usage: run_onto.sh ONTO  (cl-basic | doid-merged): 3 rounds of SABRINA and both HermiT strategies, in turn.
D=$(cd "$(dirname "$0")" && pwd)
o=$1
for r in 1 2 3; do
  TMO=600 "$D/bench.sh" "rep$r-sab-$o" -- /bin2/sabrina-query --classify "/data/$o.owl" --workers 8
  for s in hermit-creation-order hermit-individual-reuse; do
    "$D/bench.sh" "rep$r-$s-$o" -- java -Xmx4g -XX:+ExitOnOutOfMemoryError -jar /robot.jar -vv reason \
      --input "/data/$o.owl" --reasoner $s --axiom-generators "SubClass EquivalentClass ClassAssertion" \
      --output "/out/rep$r-$s-$o.ttl"
  done
done
# SABRINA's reasoned Turtle, for compare_output.py.
TMO=600 "$D/bench.sh" "mat-$o" -- /bin2/sabrina-query --materialize "/data/$o.owl" -o "/out/mat-$o.ttl" --workers 8
