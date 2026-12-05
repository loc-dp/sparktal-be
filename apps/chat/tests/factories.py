import factory
from factory.django import DjangoModelFactory

from apps.accounts.tests.factories import UserFactory
from apps.candidates.tests.factories import ApplicationFactory
from apps.chat.models import Channel, Message, MessageKind
from apps.jobs.models import Job, JobAssignment
from apps.jobs.tests.factories import JobFactory
from apps.recruiters.models import RecruiterProfile
from apps.recruiters.tests.factories import RecruiterProfileFactory


def _hold(job: Job, recruiter: RecruiterProfile) -> None:
    """Put the headhunter on the job. `bulk_create`, so no post_save receiver runs."""
    JobAssignment.objects.bulk_create(
        [JobAssignment(job=job, recruiter=recruiter)], ignore_conflicts=True
    )


class ChannelFactory(DjangoModelFactory[Channel]):
    """A candidate thread with no messages yet: the headhunter sent a CV to the job, which opened
    the thread (the submission signal), and the signal's "submitted" line is taken out again so a
    test starts from an empty thread. The headhunter also holds the job, as a real one would;
    pass `assigned=False` for one who never had it."""

    class Meta:
        model = Channel
        # The submission signal has already made the thread: fetch it, do not insert a second.
        django_get_or_create = ("application",)
        skip_postgeneration_save = True

    job = factory.SubFactory(JobFactory)
    recruiter = factory.SubFactory(RecruiterProfileFactory)
    application = factory.SubFactory(
        ApplicationFactory,
        job=factory.SelfAttribute("..job"),
        candidate__owner=factory.SelfAttribute("...recruiter"),
    )

    @factory.post_generation
    def assigned(self, create: bool, extracted: bool | None, **kwargs: object) -> None:
        if create and extracted is not False:
            _hold(self.job, self.recruiter)

    @factory.post_generation
    def empty(self, create: bool, extracted: bool | None, **kwargs: object) -> None:
        if create and extracted is not False:
            self.messages.all().delete()
            Channel.objects.filter(pk=self.pk).update(last_message_at=None)
            self.last_message_at = None


class GeneralChannelFactory(DjangoModelFactory[Channel]):
    """An old general thread of (job, headhunter), from before such threads were retired. Nothing
    makes one any more; the rows stay in the database and are out of reach through the API. The
    headhunter holds the job, so only the retirement keeps them out."""

    class Meta:
        model = Channel
        skip_postgeneration_save = True

    job = factory.SubFactory(JobFactory)
    recruiter = factory.SubFactory(RecruiterProfileFactory)
    application = None

    @factory.post_generation
    def assigned(self, create: bool, extracted: bool | None, **kwargs: object) -> None:
        if create and extracted is not False:
            _hold(self.job, self.recruiter)


class MessageFactory(DjangoModelFactory[Message]):
    class Meta:
        model = Message

    channel = factory.SubFactory(ChannelFactory)
    application = factory.SelfAttribute("channel.application")
    author = factory.SubFactory(UserFactory)
    kind = MessageKind.USER
    body = factory.Sequence(lambda n: f"Message {n}")
