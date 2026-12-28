"""What of a Claude Code session goes on when no prompt's turn does: sub-agents and workflows in the background, and
a turn it began by itself. A worker with any of it is not idle, though its turn has ended."""

# A command in the background is a process of the worker's, and found as one (agensh/team.py, `jobs`).
COMMAND = 'local_bash'
ENDED = ('completed', 'failed', 'killed', 'stopped')


class Work:
    def __init__(self, changed):
        """`changed(work)` is called with all that goes on, {id: name}, each time that changes."""
        self.changed = changed
        self.background = {}
        self.foreground = {}          # sub-agents whose end a turn waits for: their tool calls are not the worker's
        self.own_turn = False
        self.said = {}

    def follow(self, event, prompted):
        """Take in an event of the stream; `prompted` says that it is of a prompt's turn."""
        kind, subtype = event.get('type'), event.get('subtype')
        if kind == 'system':
            self.follow_task(event, subtype)
        elif not event.get('parent_tool_use_id'):
            if kind == 'result':
                self.own_turn = False
                self.foreground.clear()
            elif kind in ('assistant', 'stream_event') and not prompted:
                self.own_turn = True
        self.say()

    def follow_task(self, event, subtype):
        identifier, name = str(event.get('task_id')), str(event.get('description') or '')[:200]
        if subtype == 'background_tasks_changed':
            self.background = {str(task.get('task_id')): str(task.get('description') or '')[:200]
                               for task in event.get('tasks') or []
                               if isinstance(task, dict) and task.get('task_type') != COMMAND}
        elif subtype == 'task_started' and event.get('task_type') != COMMAND and not event.get('is_backgrounded'):
            self.foreground[identifier] = name
        elif subtype in ('task_notification', 'task_updated'):
            said = event.get('patch') if isinstance(event.get('patch'), dict) else event
            if said.get('status') in ENDED:
                self.foreground.pop(identifier, None)

    def say(self):
        work = {**self.background, **self.foreground}
        if self.own_turn:
            work['turn'] = 'a turn of its own'
        if work != self.said:
            self.said = work
            self.changed(work)
