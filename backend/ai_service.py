# backend/ai_service.py
# Everything that talks to OpenAI lives here.
# Each function follows the same 5 steps: input -> config -> messages -> API call -> parse.
import os
from dotenv import load_dotenv

load_dotenv()  # reads OPENAI_API_KEY from backend/.env

# pylint: disable=wrong-import-position
from langfuse import observe
from langfuse.langchain import CallbackHandler
from pydantic import BaseModel, Field
from langchain.chat_models import init_chat_model
from langchain_core.prompts import ChatPromptTemplate
from answer_check import (
    normalize_answer,
    remove_brackets,
    contains_whole_word,
    find_missing_accents,
)

OPEN_AI = "openai:gpt-4o-mini"
ANTHROPIC = "anthropic:claude-sonnet-5-5"

MAX_TRIES = 3  # how many times to ask the AI again if it breaks a rule

KEY_NAMES = {OPEN_AI: "OPENAI_API_KEY", ANTHROPIC: "ANTHROPIC_API_KEY"}


def has_key(provider):
    """True if an API key for this provider is set. (Later, for BYOK: read the saved settings here.)"""
    return bool(os.getenv(KEY_NAMES[provider]))


def make_model(provider, schema=None):
    """One LangChain model, shaped by the schema if there is one."""
    model = init_chat_model(provider, max_tokens=3000)
    if schema:
        model = model.with_structured_output(
            schema, method="json_schema", include_raw=True
        )
    return model


# Helper functions --------------------------------------


# AI helpers
def chat(
    messages,
    system=None,
    schema=None,
    provider=OPEN_AI,
):
    """Send messages to any provider via LangChain. Returns (text, data, answered_by)."""

    other = ANTHROPIC if provider == OPEN_AI else OPEN_AI
    usable = [p for p in (provider, other) if has_key(p)]
    if not usable:
        raise ValueError(
            "No AI key set. Add OPENAI_API_KEY or ANTHROPIC_API_KEY to backend/.env"
        )

    model = make_model(usable[0], schema)

    if len(usable) > 1:
        model = model.with_fallbacks([make_model(usable[1], schema)])

    if system:
        messages = [{"role": "system", "content": system}] + messages

    result = model.invoke(messages, config={"callbacks": [CallbackHandler()]})

    if schema:
        data = result["parsed"].model_dump() if result["parsed"] else None
        reply = result["raw"]
    else:
        data = None
        reply = result

    answered_by = reply.response_metadata.get("model_provider")
    return reply.text, data, answered_by


# Check helpers
def find_exercise_problem(data: dict, target):
    """
    checks for mistakes

    Checks the AI's exercise against our rules, in code (we don't just trust the AI).
    target: the VocabularyItem the exercise is for.
    Returns a short description of the first problem found, or None if it's fine.
    """
    if "type" not in data or "prompt" not in data or "correct_answer" not in data:
        return "missing fields"

    prompt = str(data["prompt"])
    # compare the same way grading does, so "¿cuánto cuesta?" matches "cuánto cuesta"
    answer = normalize_answer(str(data["correct_answer"]))
    term = normalize_answer(target.term)

    if prompt.count("___") != 1:
        return "needs exactly one blank"
    if answer != term:
        return "answer is not the target word"

    # Leak check. First remove the English hint in brackets, because for cognates
    # like "hotel" the hint is the answer, and that's expected.
    sentence = prompt.replace(target.definition, "")
    # regex backup check to make sure the ai didnt add any brackets etc
    sentence = remove_brackets(sentence)
    # Then look for the answer as a WHOLE word, so "de" doesn't match inside "desayuno".
    # (?<!\w) and (?!\w) mean "no letter right before / right after".
    if contains_whole_word(sentence, term):
        return "answer appears in the sentence"

    return None


# -------------------------------------------------------


# Output schemas ----------------------------------------


class ExerciseDraft(BaseModel):
    """One fill-in-the-blank exercise for the learner."""

    type: str = Field(description="Always 'fill_blank'.")
    prompt: str = Field(description="The sentence with exactly one ___ blank.")
    correct_answer: str = Field(description="The word that goes in the blank.")


# -----------------------------------------------------------

# Prompt templates ----------------------------------------

EXERCISE_TEMPLATE = ChatPromptTemplate(
    [
        ("system", "{system_prompt}"),
        (
            "human",
            """Write ONE fill-in-the-blank exercise in {domain_name} for a learner at CEFR level {level}.

Target word (this is the answer): {target_term} (meaning: {target_definition})
Optional extra words you may use: {other_words}

Rules:
- ONE short, natural sentence suitable for level {level}.
- Exactly ONE blank, written as ___, where the target word goes.
- The target word must NOT appear anywhere else in the sentence.
- Use the target word in exactly this form: "{target_term}".
- Put the English meaning in brackets right after the blank, like: ___ ({target_definition})""",
        ),
    ]
)

FEEDBACK_TEMPLATE = ChatPromptTemplate(
    [
        ("system", "{system_prompt}"),
        (
            "human",
            """A learner answered this exercise.

Exercise: {exercise_prompt}
Expected answer: {correct_answer}
Learner's answer: {user_answer}

{verdict}

Write feedback in 1-3 short sentences, in English, addressed to the learner.
If the answer is wrong, explain the mistake without being discouraging.
If it's right, confirm it and add one short useful tip.
Reply with only the feedback text, nothing else.""",
        ),
    ]
)

# -----------------------------------------------------------


# AI functions ----------------------------------------------
@observe
def generate_exercise_from_words(domain_name, system_prompt, vocabulary_items):
    target = vocabulary_items[0]
    other_words = ", ".join(item.term for item in vocabulary_items[1:]) or "none"
    level = target.cefr_level or "A1"

    messages = EXERCISE_TEMPLATE.invoke(
        {
            "system_prompt": system_prompt,
            "domain_name": domain_name,
            "level": level,
            "target_term": target.term,
            "target_definition": target.definition,
            "other_words": other_words,
        }
    ).to_messages()

    for try_number in range(1, MAX_TRIES + 1):
        _, data, _ = chat(messages, schema=ExerciseDraft)

        if data is None:
            print(f"Try {try_number}: no usable exercise")
            continue

        problem = find_exercise_problem(data, target)
        if problem is None:
            return data
        print(f"Try {try_number}: rejected ({problem}): {data}")

    raise ValueError(f"AI could not write a valid exercise after {MAX_TRIES} tries")


@observe
def evaluate_answer(
    system_prompt, exercise_prompt, correct_answer, user_answer, is_correct
):
    if is_correct:
        verdict = "The answer has already been graded as CORRECT. Explain why."
    else:
        verdict = "The answer has already been graded as INCORRECT. Explain why."

    missing = find_missing_accents(user_answer, correct_answer)
    if missing:
        verdict += f" The only mistake is a missing accent. The correct letter is: {', '.join(missing)}. Write the letter with its accent in your feedback, and show the full correct word: {correct_answer}."

    messages = FEEDBACK_TEMPLATE.invoke(
        {
            "system_prompt": system_prompt,
            "exercise_prompt": exercise_prompt,
            "correct_answer": correct_answer,
            "user_answer": user_answer,
            "verdict": verdict,
        }
    ).to_messages()

    text, _, _ = chat(messages)
    return text


# -----------------------------------------------------------
