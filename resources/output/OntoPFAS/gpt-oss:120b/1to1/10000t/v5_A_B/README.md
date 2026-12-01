# OntoPFAS, gpt-oss:120b, one-to-one, 10,000 triples: v5_A_B

Contract: resources/contracts/OntoPFAS_contract_v5.yaml. Source run: resources/output/run_20261123_224150.

    python main.py --contract OntoPFAS_contract_v5.yaml --conversation 1 --intent_selection schedule --target 10000 --unique_slots country_name --precondition_sampling preferential --preferential_slots country_id=0.75 dataset_id=0.75

- triples.json: witness answers; output.ttl: RDF graph (parser_ontopfas.py --contract OntoPFAS_contract_v5.yaml)
- output.txt: run summary; run.log: full console output (questions and answers)
- evaluation/: structural comparison with the reference; quality_report.txt: tools/evaluate_run.py
