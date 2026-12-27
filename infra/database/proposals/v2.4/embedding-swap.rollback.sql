-- Undo 20261231_01. Only while no swap is under way (pipeline_checkpoint 'embedding-swap' is absent or its status is finished, restored
-- or closed): without the function a started swap can neither go on nor go back. Vectors already rewritten stay.
DROP FUNCTION IF EXISTS public.fn_swap_embeddings(TEXT, TEXT[], public.halfvec[]);
