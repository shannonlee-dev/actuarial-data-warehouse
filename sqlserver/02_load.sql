-- CSV를 src에 넣는다. 원문을 그대로 두고 순서 번호만 붙인다.
--
-- sqlcmd 변수: folder  컨테이너 안의 폴더. 0/에 데이터셋, 1/·2/…에 추가 배치가 있다.
--              batches 추가 배치 수
-- 파일이 있는지와 제목 줄, 행마다 열 수는 sqlserver.py가 복사하면서 확인했다.
SET NOCOUNT ON;
SET XACT_ABORT ON;

DECLARE @tables TABLE (table_no int PRIMARY KEY, name sysname, sort_columns nvarchar(400));
-- 처리 순서. 끝에는 늘 파일에 적힌 순서(line_no)를 붙인다.
INSERT INTO @tables VALUES
    (1, N'contracts',    N'created_at, policy_id'),
    (2, N'coverages',    N'created_at, policy_id, coverage_id'),
    (3, N'events',       N'loaded_at, event_date, event_id'),
    (4, N'transactions', N'created_at, event_id, item'),
    (5, N'closes',       N'');

DECLARE @table_no int = 1, @name sysname, @sort nvarchar(max), @definition nvarchar(max),
        @columns nvarchar(max), @texts nvarchar(max), @sql nvarchar(max), @batch int, @rows bigint,
        @path nvarchar(400), @message nvarchar(2048);

WHILE @table_no <= 5
BEGIN
    SELECT @name = name FROM @tables WHERE table_no = @table_no;
    SELECT @sort = CONCAT(STRING_AGG(CONCAT('CAST(', TRIM(value), ' AS varbinary(400)), '), '')
                              WITHIN GROUP (ORDER BY ordinal), 'line_no')
    FROM @tables CROSS APPLY STRING_SPLIT(sort_columns, ',', 1)
    WHERE table_no = @table_no AND value <> '';

    -- 리눅스의 BULK INSERT는 CODEPAGE를 받지 않고 파일을 CP437로 읽는다. 받는 열도 CP437이면
    -- 바이트가 그대로 남는다. src로 옮길 때 그 바이트를 UTF-8 글자로 읽는다.
    -- 빈 칸에는 DEFAULT인 빈 문자열이 들어간다.
    SELECT @definition = STRING_AGG(CAST(CONCAT(name, ' varchar(400) COLLATE',
                             ' SQL_Latin1_General_CP437_BIN2 NOT NULL DEFAULT ''''')
                             AS nvarchar(max)), ', ') WITHIN GROUP (ORDER BY column_id),
           @columns = STRING_AGG(CAST(name AS nvarchar(max)), ', ')
                          WITHIN GROUP (ORDER BY column_id),
           @texts = STRING_AGG(CAST(CONCAT('CAST(CAST(', name, ' AS varbinary(400))',
                                           ' AS varchar(400))') AS nvarchar(max)), ', ')
                        WITHIN GROUP (ORDER BY column_id)
    FROM sys.columns
    WHERE object_id = OBJECT_ID(N'src.' + @name) AND name NOT IN ('seq', 'line_no');

    SET @sql = CONCAT('CREATE TABLE src.raw_', @name, ' (line_no int IDENTITY, ', @definition, ')');
    EXEC (@sql);
    -- BULK INSERT는 파일의 칸을 순서대로 넣으므로 line_no를 뺀 뷰로 받는다
    SET @sql = CONCAT('CREATE VIEW src.raw_', @name, '_columns AS SELECT ', @columns,
                      ' FROM src.raw_', @name);
    EXEC (@sql);

    SET @batch = 0;
    WHILE @batch <= $(batches)
    BEGIN
        SET @path = CONCAT('$(folder)/', @batch, '/', @name, '.csv');
        IF EXISTS (SELECT 1 FROM sys.dm_os_file_exists(@path) WHERE file_exists = 1)
        BEGIN
            -- MAXERRORS의 기본값 10은 잘못된 행을 열 개까지 말없이 버린다. 하나라도 있으면 멈춘다
            SET @sql = CONCAT('BULK INSERT src.raw_', @name, '_columns FROM ''', @path, '''',
                              ' WITH (FORMAT = ''CSV'', FIRSTROW = 2, ROWTERMINATOR = ''0x0a'',',
                              ' MAXERRORS = 0, TABLOCK); SET @rows = @@ROWCOUNT;');
            BEGIN TRY
                EXEC sp_executesql @sql, N'@rows bigint OUTPUT', @rows OUTPUT;
            END TRY
            BEGIN CATCH
                -- 7330은 파일에서 행을 읽지 못했다는 뜻이다. 디스크나 로그가 찼을 때처럼 입력 탓이
                -- 아닌 오류는 그대로 알린다
                IF ERROR_NUMBER() <> 7330 THROW;
                SET @message = CONCAT(@batch, '/', @name, '.csv: 읽지 못하는 행이 있다.',
                                      ' 400바이트가 넘는 값이 있는지 본다 (', ERROR_MESSAGE(), ')');
                EXEC clean.stop_load @message;
            END CATCH;
            -- 거래가 없는 데이터셋은 있을 수 있다. 추가 배치는 보낼 것이 없으면 파일을 뺀다
            IF @rows = 0 AND (@batch > 0 OR @name <> 'transactions')
            BEGIN
                SET @message = CONCAT(@batch, '/', @name, '.csv: 데이터 행이 없다');
                EXEC clean.stop_load @message;
            END;
        END;
        SET @batch += 1;
    END;

    SET @sql = CONCAT('INSERT INTO src.', @name, ' WITH (TABLOCK) (seq, line_no, ', @columns, ')',
                      ' SELECT ROW_NUMBER() OVER (ORDER BY ', @sort, '), line_no, ', @texts,
                      ' FROM src.raw_', @name, ';',
                      ' DROP VIEW src.raw_', @name, '_columns; DROP TABLE src.raw_', @name, ';');
    EXEC (@sql);
    SET @table_no += 1;
END;
GO
