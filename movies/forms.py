from moviebuff.reviews import LogForm

from .models import Watched


class WatchedForm(LogForm):
    class Meta:
        model = Watched
        fields = ["rating", "review", "language", "spoiler", "visibility"]
