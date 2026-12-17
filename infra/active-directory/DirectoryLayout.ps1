function New-Target {
    param([string]$Kind, [string]$Name, [string]$Parent, [string]$RelativePath, [string]$Description = '')

    $rdnType = if ($Kind -eq 'OU') { 'OU' } else { 'CN' }
    [pscustomobject]@{
        Kind = $Kind
        Name = $Name
        Parent = $Parent
        DN = "$rdnType=$Name,$Parent"
        RelativePath = $RelativePath
        Description = $Description
    }
}

function Get-DirectoryLayout {
    param([string]$CompanyOuName, [string]$domainDN)
$departmentNames = [ordered]@{
    HR  = '인사·노무'
    FIN = '재무·회계·세무'
    LGL = '법무·컴플라이언스'
    OPS = '경영운영·총무'
    CX  = '고객운영·CS'
    PLN = '기획·전략'
    ENG = '제작·개발'
    INF = '인프라·보안'
    SLS = '영업·마케팅'
}
    $root = New-Target OU $CompanyOuName $domainDN $CompanyOuName '오피스만랩 조직 및 계정 통합 관리'
    $users = New-Target OU Users $root.DN "$CompanyOuName/Users" '오피스만랩 부서별 사용자 계정 관리'
    $departmentGroups = New-Target OU DepartmentGroups $root.DN "$CompanyOuName/DepartmentGroups" '오피스만랩 부서별 보안 그룹 관리'
    $targets = @(
        $root
        $users
        foreach ($code in $departmentNames.Keys) {
            New-Target OU $code $users.DN "$CompanyOuName/Users/$code" $departmentNames[$code]
        }
        $departmentGroups
        New-Target OU RoleGroups $root.DN "$CompanyOuName/RoleGroups" '사내 애플리케이션 역할별 보안 그룹 관리'
        New-Target OU ServiceAccounts $root.DN "$CompanyOuName/ServiceAccounts" '오피스만랩 서비스 계정 관리'
        New-Target OU Retired $root.DN "$CompanyOuName/Retired" '퇴직자 및 비활성 사용자 계정 관리'
        foreach ($code in $departmentNames.Keys) {
            $name = "AD_GRP_$code"
            New-Target Group $name $departmentGroups.DN "$CompanyOuName/DepartmentGroups/$name" "$($departmentNames[$code]) — 업무톡 부서 관리용 보안 그룹"
        }
    )

    $targets
}
