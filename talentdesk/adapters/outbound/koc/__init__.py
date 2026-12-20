from talentdesk.adapters.outbound.koc.bigquery import BigQueryError as SourceError
from talentdesk.adapters.outbound.koc.bigquery import KocBigQuery
from talentdesk.adapters.outbound.koc.reader import KocReader
from talentdesk.adapters.outbound.koc.writeback import ApigeeWriteback, preview_request
from talentdesk.koc_settings import KocSettings


def reader_for(settings: KocSettings) -> KocReader:
    return KocReader(KocBigQuery(settings))


def writeback_for(settings: KocSettings) -> ApigeeWriteback:
    return ApigeeWriteback(settings)


__all__ = ["SourceError", "preview_request", "reader_for", "writeback_for"]
