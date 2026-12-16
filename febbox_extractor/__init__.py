"""FebBox title extractor.

Reads FebBox share URLs, extracts the real shared-content title from
page-specific metadata, and inserts eligible rows into public.unmatched_shares
for the existing Supabase data worker.
"""

__version__ = "1.0.0"
