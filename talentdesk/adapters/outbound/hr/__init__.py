from talentdesk.adapters.outbound.hr.bigquery import BigQueryError as SourceError
from talentdesk.adapters.outbound.hr.bigquery import HrBigQuery
from talentdesk.adapters.outbound.hr.reader import HrReader
from talentdesk.adapters.outbound.hr.writeback import ApigeeWriteback, preview_request
from talentdesk.hr_settings import HrSettings


def reader_for(settings: HrSettings) -> HrReader:
    return HrReader(HrBigQuery(settings))


def writeback_for(settings: HrSettings) -> ApigeeWriteback:
    return ApigeeWriteback(settings)


__all__ = ["SourceError", "preview_request", "reader_for", "writeback_for"]
