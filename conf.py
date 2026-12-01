import yaml
import threading
import os
import redis
import argparse
from rdflib import *
from ollama_retry import RetryingOllamaClient
from datetime import datetime
from itertools import cycle
from collections import defaultdict
from parameters import ConversationType
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.ollama import OllamaProvider

# PARAMETERS
parser = argparse.ArgumentParser()
parser.add_argument("--conversation", type=int, default=1)
parser.add_argument("--target", type=int, default=10000)
parser.add_argument("--witnesses_n", type=int, default=3)
parser.add_argument("--model_host", type=str, default='https://ollama-ccdd.pagoda.liris.cnrs.fr/ollama')
parser.add_argument("--api_key", type=str, default='sk-154b7d9623ae424ca9e362e2da0fbfdd')
parser.add_argument("--querent_model", type=str, default='gpt-oss:120b')
parser.add_argument("--witness_model", type=str, default='gpt-oss:120b')
parser.add_argument("--contract", type=str, default='HealthEQKG_contract.yaml')
parser.add_argument("--redis_port", type=int, default=6379)
parser.add_argument("--unique_slots", nargs="*", default=[],
                    help="slots whose values must never repeat (e.g. country_name); with a closed list of options, "
                         "the intent creating them stops being scheduled once every option is used")
parser.add_argument("--precondition_sampling", choices=["least_used", "preferential"], default="least_used",
                    help="least_used: offer the least-used existing IDs (default); preferential: offer one ID drawn "
                         "with probability (uses + 1) ** alpha, so well-connected entities attract more links")
parser.add_argument("--preferential_alpha", type=float, default=1.0,
                    help="strength of preferential sampling: 0 = uniform, 1 = linear (Barabasi-Albert), >1 = stronger")
parser.add_argument("--preferential_slots", nargs="*", default=None,
                    help="where preferential sampling applies (default: every slot). Each entry is a slot (country_id: usage "
                         "summed over all intents) or Intent.slot (RecordMeasurement.pfas_id: usage within that intent only), "
                         "optionally with its own alpha (country_id=0.75). The other slots keep least_used")
parser.add_argument("--seed", type=int, default=0, help="random seed for preferential sampling")
parser.add_argument("--ground_substances", action="store_true",
                    help="look up every new substance and precursor in PubChem: fix its CAS number, and ask the witness "
                         "again when the name is unknown or the compound is already registered (see grounding.py)")
parser.add_argument("--ground_properties", action="store_true",
                    help="also take the number of carbons, ether, family and functional group from the PubChem structure "
                         "and overwrite the model's values (implies --ground_substances; see grounding.py)")
parser.add_argument("--substance_candidates", nargs="?", type=int, const=8, default=0,
                    help="before the witness answers, list K real compounds (default 8) not registered yet, with their "
                         "PubChem facts, for it to choose from (resources/reference/pfas_candidates.json)")
parser.add_argument("--candidate_pool", default="auto",
                    help="where --substance_candidates takes its compounds: auto (default) = a pool downloaded from "
                         "PubChem and sized for --target (pfas_pool.py, stored in resources/cache/pfas_pool.json); "
                         "or 'file' = the fixed list in CDG_PFAS_CANDIDATES (resources/reference/pfas_candidates.json)")
parser.add_argument("--unique_cas", action="store_true",
                    help="never give the same CAS number to two entities (on by default with --ground_substances)")
parser.add_argument("--ontology_context", nargs="?", const="./resources/ontologies/ontopfas_ontology.ttl", default=None,
                    help="show the witness the ontology's definitions of the classes and properties the intent uses "
                         "(optional path to the ontology file; default the OntoPFAS one; see ontology_context.py)")
parser.add_argument("--extra_info", action="store_true",
                    help="let the witness add attributes it was not asked for, when another intent's template allows "
                         "them for an entity in the answer; they are validated and written as extra triples (extra_info.py)")
parser.add_argument("--witness_temperature", type=float, default=0.3,
                    help="sampling temperature of the witness (default 0.3, as in the original code)")
parser.add_argument("--retry_missing_names", action="store_true",
                    help="ask the witness again (at most twice) when a new entity comes without its name or title")
parser.add_argument("--conversation_length", type=int, default=0,
                    help="split the one-to-one dialogue into conversations of this many turns (0 = one conversation): "
                         "each new conversation starts with an empty chat history, on the same world")
parser.add_argument("--preferential_scope", choices=["global", "conversation"], default="global",
                    help="what preferential sampling counts: uses in the whole run (global, default) or only in the "
                         "current conversation (needs --conversation_length), so popularity restarts in each conversation")
parser.add_argument("--intent_chain", default=None,
                    help="markov: the transition file (default resources/reference/intent_chain_<contract>.json, "
                         "made by tools/learn_intent_chain.py)")
parser.add_argument("--markov_beta", type=float, default=8.0,
                    help="markov: how strongly the cardinalities pull the choice back to the contract's proportions "
                         "(0 = the chain alone; 8, the default, keeps them almost as close as schedule in simulation)")
parser.add_argument("--thread_focus", type=float, default=0.8,
                    help="markov: probability that a slot is filled with the entity of the previous turn when that "
                         "entity fits (after registering PFHxA, ask about PFHxA)")
parser.add_argument("--panels", action="store_true",
                    help="measurements come in panels: one sampling visit records several substances at the same "
                         "location, date, matrix and dataset (sizes drawn from the PDH calibration half)")
parser.add_argument("--priority_substances", action="store_true",
                    help="measured substances favour the 20 PFAS of the EU Drinking Water Directive, at the share "
                         "observed in the PDH calibration half")
parser.add_argument("--measurement_practice", default="resources/reference/measurement_practice.json",
                    help="panel sizes and priority list for --panels / --priority_substances")
parser.add_argument("--entity_context", action="store_true",
                    help="show the witness the names (and coordinates) of the existing entities named in the question, "
                         "so new data stays consistent with them (e.g. a sampling location inside the right city)")
parser.add_argument("--intent_selection", choices=["model", "schedule", "markov"], default="model",
                    help="model: the querent chooses the intent (default); schedule: the code chooses it from the cardinalities")

args = parser.parse_args()

contract_file = f"./resources/contracts/{args.contract}"
querent_llm = args.querent_model
witness_llm = args.witness_model
target_triples = args.target
num_of_witnesses = args.witnesses_n
model_host = args.model_host
redis_port = args.redis_port
api_key = args.api_key
intent_selection = args.intent_selection
entity_context = args.entity_context
ontology_context = args.ontology_context
extra_info = args.extra_info
witness_temperature = args.witness_temperature
retry_missing_names = args.retry_missing_names
name_retries = {"asked_again": 0, "fixed": 0, "still_missing": 0}
conversation_length = args.conversation_length
preferential_scope = args.preferential_scope
intent_chain = args.intent_chain
markov_beta = args.markov_beta
thread_focus = args.thread_focus
panels = args.panels
priority_substances = args.priority_substances
measurement_practice = args.measurement_practice
thread_ids = {}                      # id slots of the previous turn (markov: the thread's current entities)
conversation_index = 0
if preferential_scope == "conversation" and not conversation_length:
    exit("--preferential_scope conversation needs --conversation_length")
ground_properties = args.ground_properties
ground_substances = args.ground_substances or args.ground_properties
substance_candidates = args.substance_candidates
candidate_pool = args.candidate_pool
unique_cas = args.unique_cas or ground_substances
grounding_on = ground_substances or bool(substance_candidates) or unique_cas
unique_slots = set(args.unique_slots)
precondition_sampling = args.precondition_sampling
preferential_alpha = args.preferential_alpha
preferential_slots = None
if args.preferential_slots is not None:   # {"country_id": 1.0, "RecordMeasurement.pfas_id": 1.5, ...}
    preferential_slots = {}
    for entry in args.preferential_slots:
        name, _, a = entry.partition("=")
        preferential_slots[name] = float(a) if a else preferential_alpha
if precondition_sampling == "preferential" and args.conversation != 1:
    exit("--precondition_sampling preferential is implemented for --conversation 1 only")
if intent_selection in ("schedule", "markov") and (args.conversation != 1 or querent_llm == "llama3.3:70b"):
    exit("--intent_selection schedule is implemented for --conversation 1 with the gpt prompts only")
if args.conversation == 1:
    conversation_type = ConversationType.ONE_TO_ONE
elif args.conversation == 2:
    conversation_type = ConversationType.MANY_TO_ONE
elif args.conversation == 3:
    conversation_type = ConversationType.ONE_TO_MANY
elif args.conversation == 4:
    conversation_type = ConversationType.MANY_TO_MANY
else:
    exit("Invalid conversation type")

# ONTOLOGY READ
with open(contract_file) as f:
    contract = yaml.safe_load(f)
    ops = contract['intents']
    types = contract['types']
    instructions = contract['instructions']
    subclasses = contract['subclasses']
    precondition_slots = contract['precondition_slots']
    repeatable_terms = contract['repeatable_terms']
    unit_by_matrix = contract.get('unit_by_matrix') or []    # v7: a measurement's unit follows its matrix
ont_prefix = 'ont'
ont_uri = 'http://example.com/ontology#'
instructions_loop = cycle(instructions)
triples_files = []

run_id = datetime.now().strftime("%Y%m%d_%H%M%S")
os.makedirs(f'./resources/output/run_{run_id}', exist_ok=True)
if conversation_type == ConversationType.ONE_TO_ONE or conversation_type == ConversationType.MANY_TO_ONE:
    triples_file = f"./resources/output/run_{run_id}/triples.json"
else:
    for i in range(num_of_witnesses):
        triples_files.append([])
        triples_files[i] = f"./resources/output/run_{run_id}/triples_{i}.json"
output_file_name = f"./resources/output/run_{run_id}/output.txt"
output_file = open(output_file_name, 'w')

# RDFLIB CONFIGURATION
n = 0
for o in ops:
    n += len(ops[o]['postconditions']['triples'])

# SPARQL PREFIXES
prefixes = f"""
    PREFIX rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#>
    PREFIX owl: <http://www.w3.org/2002/07/owl#>
    PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
    PREFIX xsd: <http://www.w3.org/2001/XMLSchema#>
    PREFIX {ont_prefix}: <{ont_uri}>
"""

# DATA STRUCTURES
entities = defaultdict(list)
history_dict = []
chat_histories = [[] for _ in range(num_of_witnesses)]
turn_counter = 0
ids = []
chat_history = []
intent_history = []
num_abox = num_of_witnesses

# UTILITIES
newl = '\n'
sq = "'"
class bcolors:
    HEADER = '\033[95m'
    OKBLUE = '\033[94m'
    OKCYAN = '\033[96m'
    OKGREEN = '\033[92m'
    WARNING = '\033[93m'
    FAIL = '\033[91m'
    ENDC = '\033[0m'
    BOLD = '\033[1m'
    UNDERLINE = '\033[4m'

# CONNECTIONS
# Ollama
dialogue_generator_host = model_host
parser_host = model_host

# OLLAMA MODELS
querent_model = OpenAIChatModel(
    model_name=querent_llm,
    provider=OllamaProvider(base_url=dialogue_generator_host + '/v1')
)

witness_model = OpenAIChatModel(
    model_name=witness_llm,
    provider=OllamaProvider(base_url=dialogue_generator_host + '/v1')
)
dialogue_client = RetryingOllamaClient(
    host=dialogue_generator_host,
    headers={'Authorization': f'Bearer {api_key}'},
    capture_dir=os.getenv('CDG_OLLAMA_CAPTURE_DIR'),
    # without a timeout a dropped connection blocks the run forever (11 Nov: 3.5 h); after this many
    # seconds the request fails with httpx.ReadTimeout, which robustness.py retries like a server error
    timeout=float(os.getenv('CDG_TIMEOUT', '600')),
)

# Redis
redis = redis.Redis(host='localhost', port=redis_port, decode_responses=True, db=0)
redis.flushdb()

# PYDANTIC AI CONFIGURATION
types_def = defaultdict()
querent_time = 0
schedule_overrides = 0
witness_times = [0 for _ in range(num_of_witnesses)]
global_lock = threading.Lock()

# HALLUCINATIONS
hallucinations = {
    'dictionary_hallucination': 0,
    'missing_slot': 0,
    'false_precondition': 0
}

# TIMESTAMPS
dialogue_timestamps = list()
parsing_timestamps = list()
