from __future__ import annotations

from typing import List, Literal, Optional

from pydantic import BaseModel, Field


class BoundingBox(BaseModel):
    page: int
    x: float
    y: float
    width: float
    height: float
    page_width: float
    page_height: float
    text: str = ""


class CreateBatchRequest(BaseModel):
    batch_name: str
    position: str
    department: str = "General Operations"
    specialization: str = ""
    employment_type: str = "Full-time"
    location: str = "Kuwait City"
    batch_code: str = ""


class RenameBatchRequest(BaseModel):
    name: str = Field(min_length=1, max_length=200)


class PositionRequest(BaseModel):
    designation: Optional[str] = Field(default=None, max_length=300)
    code: Optional[str] = Field(default=None, max_length=60)
    section: Optional[str] = Field(default=None, max_length=200)
    min_degree: Optional[str] = Field(default=None, max_length=2000)
    min_experience: Optional[str] = Field(default=None, max_length=2000)


class MoveCandidateRequest(BaseModel):
    position_id: str


class UpdateCvFieldRequest(BaseModel):
    section_id: str
    field_key: str
    value: str


class HighlightRequest(BaseModel):
    section_id: Optional[str] = None
    field_key: Optional[str] = None
    query: Optional[str] = None
    page_hint: Optional[int] = None


class HighlightResponse(BaseModel):
    section_id: Optional[str] = None
    field_key: Optional[str] = None
    page: int = 1
    bounding_boxes: List[BoundingBox] = Field(default_factory=list)


class CompareCvsRequest(BaseModel):
    cv_ids: List[str] = Field(default_factory=list)


class ResolveDiscrepancyRequest(BaseModel):
    doc_id: str
    field_key: str
    choice: Literal["oracle", "document"]


class JobRequirementItem(BaseModel):
    id: str = ""
    label: str = ""
    labelAr: str = ""
    category: str = "other"
    rule: str = ""
    ruleAr: str = ""
    required: bool = True


class RequiredDocumentItem(BaseModel):
    id: str = ""
    title: str = ""
    titleAr: str = ""
    docType: Literal["civil_id", "passport", "certificate", "transcript", "other"] = "other"
    description: str = ""
    descriptionAr: str = ""
    required: bool = True


class CreateJobAnnouncementRequest(BaseModel):
    titleEn: str = ""
    titleAr: str = ""
    campaignTitle: str = ""
    campaignTitleAr: str = ""
    companyName: str = ""
    companyNameAr: str = ""
    referenceCode: str = ""
    applicationPeriod: str = ""
    applicationPeriodAr: str = ""
    requirementTags: List[str] = Field(default_factory=list)
    requirementTagsAr: List[str] = Field(default_factory=list)
    requirements: List[JobRequirementItem] = Field(default_factory=list)
    requiredDocuments: List[RequiredDocumentItem] = Field(default_factory=list)
    announcementImageUri: Optional[str] = None
    announcementMimeType: Optional[str] = None
    extractedSummary: Optional[str] = None
    extractedSummaryAr: Optional[str] = None
    sourceLanguage: Literal["en", "ar"] = "en"


class CreateApplicantRequest(BaseModel):
    name: str
    civilId: str = ""
    specialization: str = ""
    institution: str = ""
    gpa: str = ""
    nationality: str = ""
    dateOfBirth: str = ""
    gender: str = ""
