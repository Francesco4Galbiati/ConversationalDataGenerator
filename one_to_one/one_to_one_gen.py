from conf import bcolors, ops, hallucinations, redis, querent_llm
import conf
import grounding
import extra_info
import measurement_practice
from functions import write_answer,  replace_ids, dict_keys_to_snake, update_world_state, usage_key

if querent_llm == 'gpt-oss:120b' or querent_llm.startswith('claude'):
    from one_to_one.dialogue_gpt import gen_dialogue_turn
elif querent_llm == 'llama3.3:70b':
    from one_to_one.dialogue_llama import gen_dialogue_turn
else:
    exit("Model not supported at the moment")


async def __launch__(triples):

    n_t = 0
    i = 1

    '''
    Used for adding disciplines in disjointness tests
    for x in range(8):
        redis.sadd("entities:discipline_id", f"D00{x}")
    '''
        
    if conf.substance_candidates:
        grounding.prepare(triples)        # --candidate_pool auto: PubChem pool sized for this run
    turns_in_conversation = 0
    while n_t < triples:

        new_conversation = conf.conversation_length and turns_in_conversation >= conf.conversation_length
        if new_conversation:
            conf.conversation_index += 1
            turns_in_conversation = 0
            with open(conf.triples_file, 'a') as f:
                f.write(f"# conversation {conf.conversation_index}\n")
            print(f"{bcolors.OKBLUE}=== conversation {conf.conversation_index} ==={bcolors.ENDC}")
            conf.thread_ids = {}
            if conf.intent_selection == "markov":
                import intent_schedule
                intent_schedule.start_conversation()
        dialogue_turn = gen_dialogue_turn(clear=bool(new_conversation))
        turns_in_conversation += 1
            
        t = dialogue_turn
        if 'Intent' in t and 'Q' in t and 'A' in t:
            intent = t['Intent']
            question = t['Q']
            answer = t['A']
        else:
            hallucinations['dictionary_hallucination'] += 1
            continue

        if intent not in list(ops):
            hallucinations['dictionary_hallucination'] += 1
            i += 1
            continue

        print(f'{bcolors.OKGREEN}Number of triples: ' + str(n_t) + f'{bcolors.ENDC}')
        print(f"{bcolors.FAIL}====================================TURN {i}===================================={bcolors.ENDC}")
        print(f"{bcolors.WARNING}Intent: {intent}{bcolors.ENDC}")
        print(f"{bcolors.WARNING}Question: {question}{bcolors.ENDC}")
        print(f"{bcolors.WARNING}Answer: {answer}{bcolors.ENDC}")

        answer = dict_keys_to_snake(answer)
        answer = replace_ids(answer, intent, 0)
        if conf.unique_cas:
            answer = grounding.enforce_unique_cas(intent, answer)
        answer = measurement_practice.apply(intent, answer)      # --panels: same visit as the panel's first measurement
        if conf.grounding_on:
            grounding.register(intent, answer)
        extras = []
        if conf.extra_info:
            answer, extras, dropped = extra_info.split(intent, answer)
            hallucinations['dictionary_hallucination'] += dropped
        write_answer(intent, answer)
        if conf.extra_info:
            extra_info.record(intent, answer)
            for donor, data in extras:
                write_answer('+' + donor, data)
                print(f"{bcolors.OKBLUE}Extra ({donor}): {data}{bcolors.ENDC}")

        valid_slots = set(ops[intent]['postconditions']['slots']) | set(ops[intent]['preconditions']['slots'])
        for slot in answer:
            if slot not in valid_slots:
                hallucinations['dictionary_hallucination'] += 1

        expected_slots = set(ops[intent]['postconditions']['slots'])
        for slot in expected_slots:
            if slot not in answer or answer[slot] in [None, 'None']:
                hallucinations['missing_slot'] += 1

        preconditions_slots = ops[intent]['preconditions']['slots']
        for slot in preconditions_slots:
            val = answer.get(slot)
            if val not in [None, 'None']:
                if not redis.sismember(f"entities:{slot}", val):
                    hallucinations['false_precondition'] += 1
                else:
                    redis.hincrby(f"precondition_usage:one_to_one:{intent}:{slot}", val, 1)
                    if conf.preferential_scope == "conversation":
                        redis.hincrby(usage_key("one_to_one", intent, slot), val, 1)

        for a in answer:
            if answer[a] != 'None' and answer[a] is not None:
                answer[a] = str(answer[a]).replace("'", "")
                answer[a] = str(answer[a]).replace("\"", "")

        for t in ops[intent]["postconditions"]["triples"]:

            if t[0] not in answer or answer[t[0]] == 'None' or answer[t[0]] is None:
                continue
            if t[1] != 'type':
                if t[2] not in answer or answer[t[2]] == 'None' or answer[t[2]] is None:
                    continue
            if not(t[0] in ops[intent]['postconditions']['slots'] or t[0] in ops[intent]['preconditions']['slots']):
                continue

        for t in ops[intent]["postconditions"]["triples"]:
            n_t += 1
            if n_t >= triples:
                return
            
        update_world_state(answer, intent)
        measurement_practice.after_turn(intent, answer)
        conf.thread_ids = {k: v for k, v in answer.items() if k.endswith("_id") and v not in (None, "None", "")}
        i += 1
            
    return
