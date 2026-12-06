"""Use upstream training on CPU without repeated clips or extra PyTorch workers."""

import argparse

parser = argparse.ArgumentParser()
parser.add_argument("stage", choices=("sovits", "gpt"))
parser.add_argument("configuration")
args = parser.parse_args()


def single_process_loader(loader):
    def load(*positional, **options):
        options.update(
            num_workers=0,
            persistent_workers=False,
            prefetch_factor=None,
            pin_memory=False,
        )
        return loader(*positional, **options)

    return load


def unique_indices(keys):
    return list(
        dict((key, index) for index, key in reversed(list(enumerate(keys)))).values()
    )


if args.stage == "sovits":
    import sys

    sys.argv = [sys.argv[0], "--config", args.configuration]
    import s2_train as trainer

    class UniqueAudioDataset(trainer.TextAudioSpeakerLoader):
        def __init__(self, *positional, **options):
            super().__init__(*positional, **options)
            indices = unique_indices([row[0] for row in self.audiopaths_sid_text])
            self.audiopaths_sid_text = [self.audiopaths_sid_text[i] for i in indices]
            self.lengths = [self.lengths[i] for i in indices]

    trainer.TextAudioSpeakerLoader = UniqueAudioDataset
    trainer.DataLoader = single_process_loader(trainer.DataLoader)
    # s2_train reads --config at import time.
    trainer.main()
else:
    import s1_train as trainer
    from AR.data import data_module

    class UniqueSemanticDataset(data_module.Text2SemanticDataset):
        def __init__(self, *positional, **options):
            super().__init__(*positional, **options)
            indices = unique_indices(self.item_names)
            self.item_names = [self.item_names[i] for i in indices]
            self.semantic_phoneme = [self.semantic_phoneme[i] for i in indices]

    data_module.Text2SemanticDataset = UniqueSemanticDataset
    data_module.DataLoader = single_process_loader(data_module.DataLoader)
    original_trainer = trainer.Trainer
    trainer.Trainer = lambda **options: original_trainer(
        **options, enable_progress_bar=False, enable_model_summary=False
    )
    trainer.main(argparse.Namespace(config_file=args.configuration))
