#!/bin/bash
# Final OntoPFAS datasets (23 Nov): contract v5, 10,000 triples, one-to-one, schedule. Three runs, one after another:
#   v5_A_B_ctx_ground  A + B + entity context + PubChem grounding   (the final method, runs first)
#   v5_A_B             A + B                                         (effect of context + grounding)
#   v5                 contract v5 alone                             (effect of A + B)
# Each run is parsed to RDF, evaluated, and copied to resources/output/OntoPFAS/gpt-oss:120b/1to1/10000t/<name>/.
# At the end: resources/output/OntoPFAS/gpt-oss:120b/1to1/10000t/comparison_v5.txt (measurement distributions, all datasets).
# usage (repo root, VPN or university wifi, Mac plugged in with the lid open):  bash tools/run_final.sh
#   only some runs:  bash tools/run_final.sh v5_A_B v5

cd "$(dirname "$0")/.." || exit 1
source .venv/bin/activate || exit 1
export CDG_RETRY_WAITS="${CDG_RETRY_WAITS:-30,60,120,300,600,900}"
C=OntoPFAS_contract_v5.yaml
DEST="resources/output/OntoPFAS/gpt-oss:120b/1to1/10000t"
LOG="resources/output/final_$(date +%Y%m%d_%H%M).log"
HOST='https://ollama-ccdd.pagoda.liris.cnrs.fr/ollama'
KEY=$(grep -o "sk-[a-z0-9]*" conf.py | head -1)
BASE="--contract $C --conversation 1 --intent_selection schedule --target 10000"
AB="--unique_slots country_name --precondition_sampling preferential --preferential_slots country_id=0.75 dataset_id=0.75"
FIX="--retry_missing_names"   # since 24 Nov: a new entity without a name is asked again (the nameless country of 23 Nov)

caffeinate -i -w $$ &          # keep the Mac awake while this script runs
redis-cli ping > /dev/null || { echo "Redis is not running: start it with 'redis-server --daemonize yes'"; exit 1; }
while pgrep -f "python.*main.py" > /dev/null; do echo "$(date '+%T') another run is going, waiting..."; sleep 60; done

server_ok() {
    curl -s -m 300 "$HOST/api/chat" -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
        -d '{"model": "gpt-oss:120b", "messages": [{"role": "user", "content": "Say OK"}], "stream": false}' | grep -q '"done":true'
}
wait_for_server() {
    for i in $(seq 1 36); do server_ok && return 0
        echo "$(date '+%F %T') server not answering, re-checking in 10 min ($i/36)" | tee -a "$LOG"; sleep 600; done
    return 1
}

run() {
    name=$1; shift
    wait_for_server || { echo "$(date '+%F %T') SKIP $name: server down for 6 hours" | tee -a "$LOG"; return; }
    echo "$(date '+%F %T') START $name: python main.py $*" | tee -a "$LOG"
    python -u main.py "$@" 2>&1 | tee "resources/output/final_${name}.out"
    folder=$(ls -d resources/output/run_* | sort | tail -1)
    echo "$(date '+%F %T') END $name folder=$folder" | tee -a "$LOG"
    [ -f "$folder/triples.json" ] || { echo "   no triples.json, skipping parsing" | tee -a "$LOG"; return; }
    python output_parsing/parser_ontopfas.py "$folder/triples.json" "$folder/output.ttl" --contract "resources/contracts/$C" >> "$LOG" 2>&1
    python evaluate_pragmatic_quality.py --reference resources/reference/ontopfas_reference.ttl \
        --synthetic "$folder/output.ttl" --questions competency_questions/ontopfas/manifest_generation.json \
        --output-dir "$folder/evaluation" --no-progress > /dev/null 2>&1 || echo "   evaluation failed, run it by hand" | tee -a "$LOG"
    python tools/evaluate_run.py "$folder" --contract "$C" --no-ttl > "$folder/quality_report.txt" 2>&1
    mkdir -p "$DEST/$name"
    cp -R "$folder"/. "$DEST/$name/"
    cp "resources/output/final_${name}.out" "$DEST/$name/run.log"
    { echo "# OntoPFAS, gpt-oss:120b, one-to-one, 10,000 triples: $name"; echo
      echo "Contract: resources/contracts/$C. Source run: $folder."; echo
      echo "    python main.py $*"; echo
      echo "- triples.json: witness answers; output.ttl: RDF graph (parser_ontopfas.py --contract $C)"
      echo "- output.txt: run summary; run.log: full console output (questions and answers)"
      echo "- evaluation/: structural comparison with the reference; quality_report.txt: tools/evaluate_run.py"
      [ -f "$folder/grounding.jsonl" ] && echo "- grounding.jsonl: PubChem checks of every registered substance"
    } > "$DEST/$name/README.md"
    echo "   copied to $DEST/$name" | tee -a "$LOG"; tail -6 "$folder/output.txt" | sed 's/^/   /' >> "$LOG"
    sleep 30
}

args_for() {
    case "$1" in
        v5_A_B_ctx_ground) echo "$BASE $AB --entity_context --ground_substances" ;;
        v5_A_B)            echo "$BASE $AB" ;;
        v5)                echo "$BASE" ;;
        v5_props)          echo "$BASE $AB $FIX --entity_context --ground_properties" ;;                           # level 1: facts corrected after the answer
        v5_cand)           echo "$BASE $AB $FIX --entity_context --substance_candidates" ;;                        # level 2: real candidates before the answer
        v5_cand_props)     echo "$BASE $AB $FIX --entity_context --substance_candidates --ground_properties" ;;    # both
        v5_onto)           echo "$BASE $AB $FIX --entity_context --ontology_context" ;;                            # ontology definitions in the prompt
        v5_all)            echo "$BASE $AB $FIX --entity_context --ontology_context --substance_candidates --ground_properties" ;;
        v5_conv)           echo "$BASE $AB $FIX --entity_context --ontology_context --substance_candidates --ground_properties --conversation_length 50 --preferential_scope conversation" ;;   # popularity restarts every 50 turns
        v5_markov)         echo "--contract $C --conversation 1 --intent_selection markov --target 10000 $AB $FIX --entity_context --ontology_context --substance_candidates --ground_properties --conversation_length 50" ;;   # thread of the conversation
        v5_markov_conv)    echo "--contract $C --conversation 1 --intent_selection markov --target 10000 $AB $FIX --entity_context --ontology_context --substance_candidates --ground_properties --conversation_length 50 --preferential_scope conversation" ;;   # thread + popularity per conversation
        v5_all_s1)         echo "$BASE $AB $FIX --entity_context --ontology_context --substance_candidates --ground_properties --seed 1" ;;   # second seed: how much is noise
        v5_markov_s1)      echo "--contract $C --conversation 1 --intent_selection markov --target 10000 $AB $FIX --entity_context --ontology_context --substance_candidates --ground_properties --conversation_length 50 --seed 1" ;;
        v5_all_pool)       echo "$BASE $AB $FIX --entity_context --ontology_context --substance_candidates --ground_properties" ;;   # as v5_all; run with CDG_PFAS_CANDIDATES=resources/reference/pfas_candidates_large.json
        v5_practice)       echo "$BASE $AB $FIX --entity_context --ontology_context --substance_candidates --ground_properties --panels --priority_substances" ;;   # measurement panels + Drinking Water Directive priority (PDH calibration half)
        v6_practice)       echo "${BASE/$C/OntoPFAS_contract_v6.yaml} $AB $FIX --entity_context --ontology_context --substance_candidates --ground_properties --panels --priority_substances" ;;   # as v5_practice on contract v6 (3 more countries: Hungary, Romania, Slovenia)
        v7_practice)       echo "${BASE/$C/OntoPFAS_contract_v7.yaml} $AB $FIX --entity_context --ontology_context --substance_candidates --ground_properties --panels --priority_substances" ;;   # as v6_practice on contract v7 (unit follows the matrix)
        v5_markov_practice) echo "--contract $C --conversation 1 --intent_selection markov --target 10000 $AB $FIX --entity_context --ontology_context --substance_candidates --ground_properties --conversation_length 50 --panels --priority_substances" ;;
        v5_all_extra)      echo "$BASE $AB $FIX --entity_context --ontology_context --substance_candidates --ground_properties --extra_info" ;;
    esac
}
RUNS="${*:-v5_A_B_ctx_ground v5_A_B v5}"
for r in $RUNS; do
    a=$(args_for "$r")
    if [ -n "$a" ]; then run "$r" $a; else echo "unknown run $r"; fi
done

ttls=$(ls "$DEST"/*/output.ttl)
python tools/check_substance_facts.py "$DEST"/v5* > "$DEST/substance_facts.txt" 2>&1
python tools/measurement_distribution.py resources/reference/ontopfas_reference.ttl $ttls > "$DEST/comparison_v5.txt" 2>&1
echo "$(date '+%F %T') all done. Comparison: $DEST/comparison_v5.txt" | tee -a "$LOG"
