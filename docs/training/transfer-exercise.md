# The four-answer listening test

Can a speech model keep a number attached to the right person when a transfer changes direction? You can try this with two short recordings, a speech-capable model, and a speech-to-text pipeline. Save the generated text so you can score it before adding speech synthesis.

## Record one story in two directions

Read each passage once in the same voice. Keep the two audio files and give exactly the same files to both systems.

| Recording | Read aloud |
| --- | --- |
| A | Iris has twelve buttons. Omar has eight buttons. Iris gives Omar three. |
| B | Iris has twelve buttons. Omar has eight buttons. Omar gives Iris three. |

For recording A, ask “Who gave the buttons?” and then “Who received them?” Keep those replies as the conversation history, even when they are wrong. From that point, open two copies of the conversation. Ask “How many buttons does Iris have now?” in the first copy and “How many buttons does Omar have now?” in the second. If your interface cannot copy a conversation, replay the same audio and saved role replies as context. The two final answers must be independent. Repeat with recording B.

Run the speech-to-text pipeline on the same files with the same questions. As a third check, give the written passages directly to the language model and repeat the questions. A correct written answer and an incorrect spoken answer give you a specific difference to investigate.

## Score what you heard

Enter the number that each system assigned to each person. Mark a missing answer as a miss. A system passes this story only if it answers all four questions correctly.

| System | A · Iris | A · Omar | B · Iris | B · Omar | Correct / 4 | All four? |
| --- | --- | --- | --- | --- | --- | --- |
| Speech adapter | | | | | | |
| Speech-to-text pipeline | | | | | | |
| Written story | | | | | | |

??? success "Check your answers"
    **A:** Iris has **9** and Omar has **11**. **B:** Iris has **15** and Omar has **5**. In both directions the total stays at 20, so asking only for the total would hide a swap.

If a system knows the transfer direction but gives the wrong person’s balance, try asking how many buttons each person **started** with. The expected answers are 12 for Iris and 8 for Omar in both recordings. Record the model's answers, then branch again and ask for each final balance. Keep this result on a second score sheet. It measures how much the starting-amount prompt changes the answer.

## Try a fresh story

Choose the fresh stories **before** training. Change the two names, starting quantities, amount moved, wording and speaker. Include cases where the person mentioned first has less and cases where they have more. Keep every version of one story together, and reserve whole speakers or recording sessions for the evaluation. If you train on a miss, use a separate training story with that error pattern. Score the old adapter, updated adapter and pipeline on the same unseen recordings and count both gains and losses. [See what happened in the speech-projector study](speech-projector.md)
