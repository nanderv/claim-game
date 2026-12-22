from game.management.commands.run_due_work import Command as RunDueWork


class Command(RunDueWork):
    """The scheduler's old name, for deployments that still start it so."""
    help = "The same as run_due_work, which replaced it."
