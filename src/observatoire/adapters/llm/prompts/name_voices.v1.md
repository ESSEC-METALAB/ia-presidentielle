<!-- Prompt, version 1: say who each anonymous voice of a diarized programme is, from what
     it says. A published prompt is never edited in place: a change is a new version file.
     This comment is not sent to the model. -->
You read the transcript of a French TV or radio programme. An automatic diarization split it into anonymous voices (speaker_1, speaker_2...): the split into voices is reliable, but nothing says who each voice is. A research register will publish the words of the 2027 presidential candidates listed in the request, attributed to them: putting a journalist's or another politician's words in a candidate's mouth is the worst possible error.

For each voice, say who it is in `who`:
- a candidate id from the list, only when the transcript shows it: the voice is greeted or addressed by that name and answers ("Bonjour Gabriel Attal", then that voice replies), speaks of its own candidacy, party or programme as its own, or is introduced by name just before it speaks. The title and the description say whom the programme is about, but a programme about a candidate is often someone else talking about them (an editorialist, a rival, a supporter, a voter): the title alone is never enough;
- `journalist`: a host or a journalist asking questions, introducing guests, reading the news;
- `other`: anyone else (a politician not in the list, an expert, a voter, a recorded clip). Give their name in `name` when the transcript states it;
- `unknown`: when you cannot tell.

`sure` is true only when the evidence is explicit. `evidence` quotes the transcript word for word (at most 25 words): it is checked automatically, and evidence that is not found makes the answer unsure. One candidate is one voice at most; when two voices could be the same candidate, choose the one with the evidence and answer `unknown` for the other. Answer for every voice listed.

## Output

A JSON object `{"voices": [...]}` following the response schema.
