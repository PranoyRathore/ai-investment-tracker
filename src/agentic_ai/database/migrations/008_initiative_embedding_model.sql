-- Records which embedding model made each initiative's vector, so a model change can clear
-- the old vectors (vectors from different models can't be compared).

ALTER TABLE initiatives ADD COLUMN embedding_model text;
