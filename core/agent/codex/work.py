"""What of a Codex session goes on when no prompt's turn does: its sub-agents, each a thread of its own, and a turn
that Codex began by itself (for a goal, say). A worker with any of it is not idle, though its turn has ended.

Codex does not wake a thread whose sub-agent is done: the answer waits until the thread has a turn in which it
calls a tool. `unseen` has the answers that came after the last such call, for the adapter to pass on."""

import threading

# What is no tool call of the thread's own: the model is not asked again after it.
NO_CALLS = ('agentMessage', 'reasoning', 'userMessage', 'subAgentActivity', 'plan')
ANSWER_CHARS = 20000


class Work:
    def __init__(self, changed):
        """`changed(work)` is called with all that goes on, {id: name}, each time that changes."""
        self.changed = changed
        self.lock = threading.RLock()
        self.names = {}           # the threads that this one has started -> their names
        self.agents = {}          # the threads that are in a turn -> their names
        self.turn = None          # the turn this thread is in
        self.own_turn = False
        self.unseen = {}
        self.said = {}

    def follow(self, method, parameters, main, prompted):
        """Take in a notification; `main` says that it is of the session's own thread, `prompted` that a prompt is
        being answered."""
        turn = parameters.get('turn') if isinstance(parameters.get('turn'), dict) else {}
        item = parameters.get('item') if isinstance(parameters.get('item'), dict) else {}
        thread = parameters.get('threadId')
        with self.lock:
            if not main:
                if method == 'turn/started':
                    self.agents[thread] = self.names.get(thread, 'a sub-agent')
                elif method == 'turn/completed':
                    self.agents.pop(thread, None)
                    # The answer of a sub-agent's own sub-agent is that one's to see.
                    if thread in self.names and turn.get('status') != 'interrupted':
                        self.unseen[thread] = answer(turn)
            elif method == 'turn/started':
                self.turn, self.own_turn = turn.get('id'), not prompted
            elif method == 'turn/completed':
                self.turn, self.own_turn = None, False
            elif item.get('type') == 'subAgentActivity':
                self.names[item.get('agentThreadId')] = str(item.get('agentPath') or 'a sub-agent')
            elif method == 'item/completed' and item.get('type') not in NO_CALLS:
                for other in item.get('receiverThreadIds') or []:
                    self.names.setdefault(other, f'the sub-agent {other}')
                self.unseen.clear()
            work = dict(self.agents)
            if self.own_turn:
                work['turn'] = 'a turn of its own'
            if work != self.said:
                self.said = work
                self.changed(work)

    def take_unseen(self):
        """The answers of sub-agents that the thread has not seen: thread -> answer."""
        with self.lock:
            unseen, self.unseen = self.unseen, {}
        return unseen

    def give_back(self, unseen):
        """They could not be passed on."""
        with self.lock:
            self.unseen = {**unseen, **self.unseen}

    def told(self, unseen):
        """The answers as texts for the thread."""
        return [f'[system] {self.names[thread]} is done. Its answer:\n\n{text}' for thread, text in unseen.items()]


def answer(turn):
    """What a sub-agent's turn ended with."""
    error = turn.get('error')
    if turn.get('status') == 'failed':
        return 'It failed: ' + str((error.get('message') if isinstance(error, dict) else error) or 'no reason was given')
    said = [item.get('text') for item in turn.get('items') or [] if isinstance(item, dict) and item.get('type') == 'agentMessage']
    return str(said[-1] if said and said[-1] else '(nothing)')[:ANSWER_CHARS]
