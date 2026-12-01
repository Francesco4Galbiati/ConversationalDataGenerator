# OntoPFAS, gpt-oss:120b, one-to-one, 10,000 triples: v5

Contract: resources/contracts/OntoPFAS_contract_v5.yaml. Source run: resources/output/run_20261124_014008.

    python main.py --contract OntoPFAS_contract_v5.yaml --conversation 1 --intent_selection schedule --target 10000

- triples.json: witness answers; output.ttl: RDF graph (parser_ontopfas.py --contract OntoPFAS_contract_v5.yaml)
- output.txt: run summary; run.log: full console output (questions and answers)
- evaluation/: structural comparison with the reference; quality_report.txt: tools/evaluate_run.py
