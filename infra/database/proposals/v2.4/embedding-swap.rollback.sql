-- Undo 20261231_01. Only while no swap is under way (pipeline_checkpoint 'embedding-swap' is absent or its status is finished, restored
-- or closed): without the function a started swap can neither go on nor go back. Vectors already rewritten stay.
-- Without the second function the API no longer notices that the stored vectors come from another model than its own.
DROP FUNCTION IF EXISTS public.fn_swap_embeddings(TEXT, TEXT[], public.halfvec[]);
DROP FUNCTION IF EXISTS public.fn_stored_embedding_model();
