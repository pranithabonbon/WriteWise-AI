#!/bin/sh
set -eu
python -m pip install -r requirements.txt
python -c "import nltk; nltk.download('punkt_tab', download_dir='./nltk_data', raise_on_error=True); nltk.data.path.insert(0, './nltk_data'); nltk.word_tokenize('Build check.')"
